#!/usr/bin/env python3
"""defaultAlerts.extraAlerts and defaultAlerts.disabled (0.1.98): the additive way to customise the alert set.

Setting defaultAlerts.alerts replaces the whole curated list (Helm replaces a list wholesale). The two keys
are the supported way to change it:

  1. Default. Empty extraAlerts and disabled render exactly the alerts of values.yaml (the core tier, in
     order), the same as leaving the keys unset.
  2. extraAlerts. An extra renders next to every default; its %NOT_PAUSED% is substituted; the tier and
     containerLogs gates apply to it as to a default (an extended extra is absent until
     defaultAlerts.extended, a containerLogs extra is absent when containerLogs is false); a metricRef extra
     keeps its metricRef.
  3. disabled. A named default is gone and nothing else is.
  4. Refusals. An extra named like a default, two extras with one name, a disabled name that matches no
     default, and a disabled name that is an extra, each FAIL the render with a message naming the entry.
  8. One composition, one alert. sre-krateo-composition-observe-failure leaves refused compositions out exactly while
     sre-krateo-composition-refused renders; switched off in any way, its where is the plain one and they count there.
     Counter-tests: a template that ignores whether that alert renders fails the same expectations.
  9. opensIncident (0.1.142). Exactly the metric alerts of OPENS render spec.opensIncident: true, each with a runbook that says who ends the incident, and every metric
     alert has a decision here (docs/alerts.md has the reasons). An extra may set it; absent and false render nothing; on an alert that is not a metric alert the render
     fails, and a value that is not a boolean is refused by the schema. Counter-tests: a template that drops the field, or sets it on every metric alert, is found.
  10. platformParts (0.1.142). sre-platform-part-down renders once per part: its name, Deployment and namespace filled in everywhere, one series (no groupBy), Critical,
     an incident, below 1 for ten 1-minute windows. An own list, an empty one, a part twice, a name another alert has, `disabled` for the whole entry, for one part and for
     a part that is not there, and an own alerts list. Counter-tests: a template that forgets the labels, renders the entry once instead of per part, or ignores a part that is
     switched off, is found.
  5. The schema declares both keys, the item schema is shared with alerts, and an unknown field in an extra
     is rejected.

Run: python3 tests/default-alerts-customise.py [repo-root]     Needs helm (the subchart is vendored) and PyYAML.
"""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import line_source  # noqa: E402
import platform_parts  # noqa: E402  (an alert per part of the platform)

CHART = "charts/krateo-observability"
# Metric alerts: does a firing open an incident? docs/alerts.md, "Metric alerts that open an incident", has the reason for each.
OPENS = {"sre-clickhouse-disk-headroom", "sre-volume-almost-full", "sre-session-relay-metering-dropped", "sre-session-relay-creditstate-missing",
         "sre-session-relay-creditstate-corrupt", "sre-session-relay-creditstate-unhealthy", "sre-session-relay-permissions-corrupt", "sre-platform-part-down"}
OPENS_NOT = {"sre-volume-filling", "sre-container-not-ready", "sre-krateo-composition-objects-shared", "sre-gateway-config-rejected-metric", "sre-gateway-config-skipped-metric",
             "cmp-slo-api-p95", "cmp-slo-api-error-ratio", "cmp-slo-metrics-overflow"}
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def helm(root, *args):
    return subprocess.run(["helm", "template", "obs", str(root / CHART), "-n", "krateo-system", *args],
                          capture_output=True, text=True)


def alerts(root, *args):
    r = helm(root, *args)
    if r.returncode:
        raise SystemExit(f"helm template failed: {r.stderr}")
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(r.stdout) if d and d["kind"] == "Alert"}


def extra(name, **kw):
    return {"name": name, "threshold": 1, "thresholdType": "above", "interval": "15m", "where": "1", **kw}


def js(key, value):
    return ["--set-json", f"defaultAlerts.{key}=" + json.dumps(value)]


def refused(root, needle, *args):
    r = helm(root, *args)
    return r.returncode != 0 and needle in r.stderr


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    values = yaml.safe_load((root / CHART / "values.yaml").read_text())
    da = values["defaultAlerts"]
    written = da["alerts"]
    da["alerts"] = [a for a in platform_parts.expand(da) if a.get("gate") != "securityLogReads"]   # as they render: an alert per part of the platform
    # the two alerts of the record of reads render only with global.securityLogReads and the roles it needs: tests/security-log-reads-docker.py has them
    PART, parts = "sre-platform-part-down", da["platformParts"]
    tier = lambda a: (a.get("fromMaintenanceSync") or {}).get("tier") or a.get("tier", "core")   # the sync is on by default, so an entry's form for it is what renders
    core = [a["name"] for a in da["alerts"] if tier(a) != "extended" and a.get("gate", "maintenanceSync") in ("maintenanceSync", "auditPage", "schemaApplier")]  # a gated entry waits for its off-by-default switch; these three are on by default
    paused = next(a["name"] for a in da["alerts"]
                  if "%NOT_PAUSED%" in (a.get("where") or "") and a.get("tier", "core") != "extended")
    victim = core[0]

    print("== 1. default")
    check(da["extraAlerts"] == [] and da["disabled"] == [], "values.yaml: extraAlerts and disabled default to []")
    base = alerts(root)
    check(list(base) == core, f"the default render is the {len(core)} core alerts of values.yaml, in order")
    check(alerts(root, *js("extraAlerts", []), *js("disabled", [])) == base, "explicit empty extraAlerts and disabled render the same")

    print("\n== 2. extraAlerts")
    pn = extra("x-paused", where="%NOT_PAUSED% AND 1")
    got = alerts(root, *js("extraAlerts", [pn, extra("x-plain")]))
    check(set(got) == set(base) | {"x-paused", "x-plain"}, "every default still renders and both extras are added")
    check(all(got[n] == base[n] for n in base), "the defaults are unchanged by adding extras")
    w = got["x-paused"]["spec"]["where"]
    check("%NOT_PAUSED%" not in w and "ReconcilePaused" in w, "an extra's %NOT_PAUSED% is substituted, as a default's is")
    check(got["x-plain"]["metadata"]["labels"]["krateo.io/defaults-set"] == "krateo-observability", "an extra carries the defaults-set label")
    ext = [extra("x-ext", tier="extended"), extra("x-logs", signal="containerLogs")]
    check("x-ext" not in alerts(root, *js("extraAlerts", ext)), "an extended-tier extra is absent without defaultAlerts.extended")
    check("x-ext" in alerts(root, *js("extraAlerts", ext), "--set", "defaultAlerts.extended=true"), "an extended-tier extra renders with extended")
    check("x-logs" in alerts(root, *js("extraAlerts", ext)) and "x-logs" not in alerts(root, *js("extraAlerts", ext), "--set", "defaultAlerts.containerLogs=false"),
          "a containerLogs extra is dropped when containerLogs is false")
    m = extra("x-metric", metricRef="clickhouse-disk-available", aggregation="min")
    check(alerts(root, *js("extraAlerts", [m]))["x-metric"]["spec"]["metricRef"]["name"] == "clickhouse-disk-available", "an extra's metricRef is rendered")
    check(refused(root, "not a plain decimal", *js("extraAlerts", [extra("x-bad", threshold="abc")])), "the template's own checks apply to an extra (a non-numeric threshold fails)")

    print("\n== 3. disabled")
    got = alerts(root, *js("disabled", [victim]))
    check(victim not in got and set(got) == set(base) - {victim}, f"{victim} disappears and no other alert does")
    got = alerts(root, *js("disabled", [victim]), *js("extraAlerts", [extra("x-plain")]))
    check(set(got) == (set(base) - {victim}) | {"x-plain"}, "disabled and extraAlerts combine")
    ext_default = next((a["name"] for a in da["alerts"] if tier(a) == "extended"), None)
    if ext_default:
        check(ext_default not in alerts(root, *js("disabled", [ext_default]), "--set", "defaultAlerts.extended=true"), "an extended-tier default can be disabled")
    check(set(alerts(root, *js("disabled", [paused]))) == set(base) - {paused}, f"{paused} (a %NOT_PAUSED% default) can be disabled")

    print("\n== 4. refusals")
    check(refused(root, f'"{victim}" is already the name of a default alert', *js("extraAlerts", [extra(victim)])), "an extra named like a default fails")
    check(refused(root, f'"{victim}" is already the name of a default alert', *js("extraAlerts", [extra(victim)]), *js("disabled", [victim])),
          "an extra named like a DISABLED default still fails")
    check(refused(root, '"x-dup" is listed twice', *js("extraAlerts", [extra("x-dup"), extra("x-dup")])), "two extras with one name fail")
    check(refused(root, '"sre-no-such-alert" matches no alert', *js("disabled", ["sre-no-such-alert"])), "a disabled name that matches no default fails")
    check(refused(root, '"x-plain" matches no alert', *js("disabled", ["x-plain"]), *js("extraAlerts", [extra("x-plain")])), "a disabled name that is an extra fails")
    check(refused(root, "matches no alert", *js("disabled", [victim.upper()])), "a disabled name with the wrong case fails")

    print("\n== 5. schema")
    schema = json.loads((root / CHART / "values.schema.json").read_text())
    props = schema["properties"]["defaultAlerts"]["properties"]
    check(props["alerts"]["items"] == props["extraAlerts"]["items"] == {"$ref": "#/$defs/defaultAlert"}, "alerts and extraAlerts share one item schema")
    check(props["disabled"]["type"] == "array" and props["disabled"]["items"]["type"] == "string" and props["disabled"]["uniqueItems"] is True,
          "disabled is an array of unique strings")
    check(helm(root, *js("extraAlerts", [extra("x-typo", thresholdd=1)])).returncode != 0, "an unknown field in an extra is rejected by the schema")
    check(helm(root, *js("extraAlerts", [{"name": "x-short"}])).returncode != 0, "an extra missing required fields is rejected by the schema")
    check(helm(root, *js("disabled", [victim, victim])).returncode != 0, "a duplicated disabled name is rejected by the schema")

    print("\n== 6. severity")
    levels = ("Critical", "High", "Medium", "Low")
    everything = ["--set", "defaultAlerts.extended=true", "--set", "defaultAlerts.sessionRelay.enabled=true", "--set", "defaultAlerts.gates.gatewayRejectsMetric=true", "--set", "defaultAlerts.gates.gatewayWarningsMetric=true", "--set", "defaultAlerts.gates.postgresBackupCheck=true", "--set", "defaultAlerts.gates.certificateAuthorities=true", "--set", "defaultAlerts.gates.authnRunningLine=true", "--set", "defaultAlerts.gates.authnCertificateTimeouts=true", "--set", "defaultAlerts.gates.nightlyReview=true", "--set", "defaultAlerts.gates.controlPlaneRollback=true", "--set", "defaultAlerts.gates.usageNotWritten=true"]
    every = alerts(root, *everything)
    # the rules that stand in where container logs are not collected render only there, so they come from that render, and from no other
    stand_in = {a["name"] for a in da["alerts"] if a.get("gate") == "withoutContainerLogs"}
    check(not stand_in & set(every), f"no rule that stands in renders beside the container-log rules ({sorted(stand_in & set(every))})")
    every.update({n: d for n, d in alerts(root, *everything, "--set", "defaultAlerts.containerLogs=false").items() if n in stand_in})
    check(len(every) == len(da["alerts"]), f"every defaultAlerts.alerts entry renders with extended, sessionRelay and the gates on ({len(every)})")
    bad = sorted(n for n, d in every.items() if d["spec"].get("severity") not in levels)
    check(not bad, f"every default alert renders a spec.severity of Critical, High, Medium or Low (bad: {bad})")
    check(all(a.get("severity") == every[a["name"]]["spec"]["severity"] for a in da["alerts"]), "the rendered severity is the one values.yaml sets")
    sch = json.loads((root / CHART / "values.schema.json").read_text())["$defs"]["defaultAlert"]["properties"]["severity"]
    check(sch["enum"] == list(levels) and "default" not in sch, "the schema's severity is exactly the four values and has no default")
    got = alerts(root, *js("extraAlerts", [extra("x-sev", severity="Critical"), extra("x-nosev")]))
    check(got["x-sev"]["spec"]["severity"] == "Critical", "an extraAlerts entry with severity renders it")
    check("severity" not in got["x-nosev"]["spec"], "an extraAlerts entry without severity renders no severity field")
    check(all(got[n] == base[n] for n in base), "the defaults are unchanged by adding extras with and without severity")
    check(helm(root, *js("extraAlerts", [extra("x-bad", severity="Urgent")])).returncode != 0, "an invalid severity in extraAlerts is refused by the schema")
    check(helm(root, *js("extraAlerts", [extra("x-low", severity="critical")])).returncode != 0, "the severity enum is case-sensitive")
    custom = [{k: v for k, v in a.items() if k != "severity"} for a in da["alerts"][:2]]
    check(helm(root, *js("alerts", [{**a, "severity": "Sev1"} for a in custom])).returncode != 0, "an invalid severity in alerts is refused by the schema")
    nosev = alerts(root, *js("alerts", custom))
    check(set(nosev) == {a["name"] for a in custom} and all("severity" not in d["spec"] for d in nosev.values()),
          "an alerts entry without severity renders no severity field")

    print("\n== 7. about-composition annotation (0.1.119)")
    key = "observability.krateo.io/about-composition"
    # Since 0.1.120 seven of them also carry the mark that their OK means recovered (hack/check-ok-means-recovered.py decides which).
    mark = "observability.krateo.io/ok-means-recovered"
    marked = {a["name"] for a in da["alerts"] if (a.get("metadataAnnotations") or {}).get(mark) == "true"}
    # Since 0.1.138 many say that the rows shown with them are not the cause (hack/check-alert-records-mark.py decides which).
    records = "observability.krateo.io/records"
    context = {a["name"] for a in da["alerts"] if (a.get("metadataAnnotations") or {}).get(records) == "context"}
    want = {n: {key: "false", **({mark: "true"} if n in marked else {}), **({records: "context"} if n in context else {})} for n in every}
    check(all(d["metadata"].get("annotations") == want[n] for n, d in every.items()),
          f"every shipped alert ({len(every)}) carries {key}: \"false\", {len(marked & set(every))} of them also {mark}, {len(context & set(every))} also {records}, and nothing else")
    check(0 < len(marked) < len(every), f"some alerts carry the mark and some don't ({len(marked)} of {len(every)})")
    got = alerts(root, *js("extraAlerts", [extra("x-plain"), extra("x-own", metadataAnnotations={"a/b": "c"}),
                                           extra("x-about", metadataAnnotations={key: "true"})]))
    check("annotations" not in got["x-plain"]["metadata"], "an extraAlerts entry gets no chart annotation")
    check(got["x-own"]["metadata"]["annotations"] == {"a/b": "c"}, "an extraAlerts entry keeps its own annotations only")
    check(got["x-about"]["metadata"]["annotations"] == {key: "true"}, "an extraAlerts entry may set the annotation itself")
    own = [{**a, "metadataAnnotations": {key: "true", "x/y": "z"}} for a in da["alerts"][:1]]
    check(alerts(root, *js("alerts", own))[own[0]["name"]]["metadata"]["annotations"] == {key: "true", "x/y": "z"},
          "a shipped entry's own metadataAnnotations win over the chart's")
    check(all(got[n]["metadata"]["annotations"] == want[n] for n in base), "adding extras leaves every shipped alert's annotation as it was")
    check(helm(root, *js("extraAlerts", [extra("x-badann", metadataAnnotations={"a": 1})])).returncode != 0, "a non-string annotation value is refused by the schema")

    print("\n== 8. a refused composition is always in one of the two alerts (0.1.130)")
    REF, OBS, TOKEN = "sre-krateo-composition-refused", "sre-krateo-composition-observe-failure", "%REFUSED_COMPOSITIONS_APART%"
    entry = next(a for a in da["alerts"] if a["name"] == OBS)
    form = entry["fromContainerLogs"]   # what renders where container logs are collected; the entry's own fields (events) where they are not
    check(entry["where"].endswith(TOKEN) and form["where"].endswith(TOKEN), f"values.yaml: both wheres of {OBS} end with {TOKEN}")
    without = [entry]  # short: the whole list does not fit into one command-line argument
    copy = {**next(a for a in da["alerts"] if a["name"] == REF), "name": "x-own-refused"}
    # label, arguments, does the refused alert render
    states = [("default", [], True), ("extended", ["--set", "defaultAlerts.extended=true"], True), ("another alert disabled", js("disabled", ["sre-krateo-provider-connection-failure"]), True),
              ("disabled by name", js("disabled", [REF]), False), ("containerLogs false", ["--set", "defaultAlerts.containerLogs=false"], False),
              ("an own alerts list without it", js("alerts", without), False), ("disabled, with an own copy under another name", js("disabled", [REF]) + js("extraAlerts", [copy]), False)]

    def wrong_states(where_root):
        """The states in which the observe-failure alert is not what it has to be."""
        out = []
        for label, args, on in states:
            got = alerts(where_root, *args)
            spec = got[OBS]["spec"]
            w, d = spec["where"], spec["description"]
            source = entry if "defaultAlerts.containerLogs=false" in args else form
            plain = line_source.fill(root, source["where"].replace(TOKEN, ""))
            left_out = w.startswith(plain + " AND (JSONExtractString(Body, 'kind'), ") and "NOT IN (SELECT" in w and "'composition refused'" in w and REF in d
            counted = w == plain and d == source["description"]
            if (REF in got) != on or not (left_out if on else counted) or "%" in w:
                out.append(label)
        return out

    bad = wrong_states(root)
    check(not bad, f"{OBS} leaves refused compositions out while {REF} renders, and has the plain where and description when it does not ({len(states)} states; wrong: {bad})")
    with tempfile.TemporaryDirectory() as tmp:
        changed = pathlib.Path(tmp) / "changed"
        shutil.copytree(root / CHART, changed / CHART)
        tpl = changed / CHART / "templates" / "default-alerts.yaml"
        text, cond = tpl.read_text(), f'{{{{- if has "{REF}" $shippedNames }}}}'
        check(text.count(cond) == 1, "the template asks once whether the alert renders")
        off = [label for label, _, on in states if not on]
        for what, new, want in (("always leaves them out", "{{- if true }}", off), ("never leaves them out", "{{- if false }}", [label for label, _, on in states if on]),
                                ("reads only defaultAlerts.disabled", f'{{{{- if not (has "{REF}" ($.Values.defaultAlerts.disabled | default list)) }}}}', off[1:3])):
            tpl.write_text(text.replace(cond, new))
            got = wrong_states(changed)
            check(got == want, f"counter-test: a template that {what} is found in {want} ({got})")

    print("\n== 9. opensIncident (0.1.142)")
    metric = {a["name"] for a in written if a.get("metricRef")}
    check(metric == OPENS | OPENS_NOT and not OPENS & OPENS_NOT, f"every metric alert has a decision (without one: {sorted(metric - OPENS - OPENS_NOT)}; gone: {sorted((OPENS | OPENS_NOT) - metric)})")
    opens = lambda got: {n for n, d in got.items() if "opensIncident" in d["spec"]}
    per_part = {f"{PART}-{p['name']}" for p in parts}
    rendered = lambda names: names - {PART} | (per_part if PART in names else set())   # the names of values.yaml, as they render
    OPEN = rendered(OPENS)
    check(opens(every) == OPEN and all(every[n]["spec"]["opensIncident"] is True for n in OPEN), f"exactly these {len(OPEN)} render opensIncident: true ({sorted(opens(every))})")
    check(opens(base) == OPEN & set(base) and OPEN - set(base) == {"sre-session-relay-permissions-corrupt"}, f"all but the one behind its gate are in the default render ({len(opens(base))})")
    quiet = sorted(n for n in OPEN if "close it by hand" not in every[n]["spec"].get("runbook", ""))
    check(not quiet, f"each of them says in its runbook that a person closes the incident (missing: {quiet})")
    long = {n: (len(d["spec"].get("runbook", "")), len(d["spec"].get("description", ""))) for n, d in every.items() if n in rendered(metric)}
    check(all(r <= 3072 and r + 2 + t <= 4096 for r, t in long.values()), f"their texts fit (longest runbook {max(r for r, _ in long.values())} of 3072)")
    page = (root / "docs/alerts.md").read_text().split("## Metric alerts that open an incident", 1)[1].split("\n## ", 1)[0]
    rows = {n: line.split("|")[2].strip().startswith("yes") for line in page.splitlines() if line.startswith("| `") for n in line.split("|")[1].replace("`", "").replace(" ", "").split(",")}
    check(rows == {n: n in OPENS for n in metric}, "docs/alerts.md names every metric alert with the same decision")

    grouped = dict(metricRef="volume-used-percent", aggregation="min", groupBy=["k8s.namespace.name", "k8s.persistentvolumeclaim.name"])
    trio = [{k: v for k, v in extra(n, **grouped, **kw).items() if k != "where"} for n, kw in (("x-opens", {"opensIncident": True}), ("x-false", {"opensIncident": False}), ("x-unset", {}))]
    got = alerts(root, *js("extraAlerts", trio))
    check(got["x-opens"]["spec"].get("opensIncident") is True and got["x-opens"]["spec"]["groupBy"] == grouped["groupBy"], "an extra metric alert with opensIncident renders it, beside its groupBy")
    check(not {"x-false", "x-unset"} & opens(got), "false and absent render no field")
    check(all(got[n] == base[n] for n in base), "the defaults are unchanged by it")
    filling = {**next(a for a in da["alerts"] if a["name"] == "sre-volume-filling"), "name": "x-volume-filling", "opensIncident": True}
    got = alerts(root, *js("disabled", ["sre-volume-filling"]), *js("extraAlerts", [filling]))
    check(opens(got) == opens(base) | {"x-volume-filling"} and "sre-volume-filling" not in got, "a default that opens none is switched on by disabling it and adding a copy")
    silent = {k: v for k, v in next(a for a in da["alerts"] if a["name"] == "sre-volume-almost-full").items() if k != "opensIncident"}
    got = alerts(root, *js("disabled", ["sre-volume-almost-full"]), *js("extraAlerts", [{**silent, "name": "x-almost-full"}]))
    check(opens(got) == opens(base) - {"sre-volume-almost-full"} and "x-almost-full" in got, "a default that opens one is switched off the same way")
    got = alerts(root, *js("alerts", [{**filling, "name": "x-own"}, silent]))
    check(opens(got) == {"x-own"} and set(got) == {"x-own", "sre-volume-almost-full"}, "an own alerts list decides for itself, and an entry written before 0.1.142 stays without the field")
    says = "opensIncident is for a metric alert"
    check(refused(root, says, *js("extraAlerts", [extra("x-log", opensIncident=True)])), "on an alert that counts log lines the render fails and says why")
    check("x-log" in alerts(root, *js("extraAlerts", [extra("x-log", opensIncident=False)])), "false on such an alert is accepted and renders nothing")
    check(helm(root, *js("extraAlerts", [{**trio[0], "opensIncident": "true"}])).returncode != 0, "a value that is not a boolean is refused by the schema")
    prop = schema["$defs"]["defaultAlert"]["properties"]["opensIncident"]
    check(prop["type"] == "boolean" and "default" not in prop, "the schema's opensIncident is a boolean without a default")
    with tempfile.TemporaryDirectory() as tmp:
        changed = pathlib.Path(tmp) / "changed"
        shutil.copytree(root / CHART, changed / CHART)
        tpl = changed / CHART / "templates" / "default-alerts.yaml"
        text, cond, line = tpl.read_text(), "{{- if .opensIncident }}", "  opensIncident: true\n"
        check(text.count(cond) == 1 and text.count(line) == 1, "the template sets the field in one place")
        for what, new, want in (("drops the field", text.replace(line, ""), set()), ("sets it on every metric alert", text.replace(cond, "{{- if .metricRef }}"), rendered(metric) & set(base))):
            tpl.write_text(new)
            got = opens(alerts(changed))
            check(got == want and got != opens(base), f"counter-test: a template that {what} is found ({len(got)} alerts instead of {len(opens(base))})")

    print("\n== 10. platformParts (0.1.142)")
    def part_faults(got, want):
        """What is wrong with the alerts of the parts `want` ({part: (deployment, namespace, title)}) in a render."""
        out = [f"rendered {sorted(n for n in got if n.startswith(PART))}"] if {n for n in got if n.startswith(PART)} != {f"{PART}-{p}" for p in want} else []
        for p, (deployment, namespace, title) in want.items():
            spec = got.get(f"{PART}-{p}", {}).get("spec", {})
            if spec.get("labels") != {"k8s.namespace.name": namespace, "k8s.deployment.name": deployment}:
                out.append(f"{p}: labels {spec.get('labels')}")
            texts = [spec.get(f, "") for f in ("displayName", "description", "runbook")]
            if "%PLATFORM_" in json.dumps(spec) or not all(title in x for x in texts[:2]) or not all(deployment in x and namespace in x for x in texts[1:]):
                out.append(f"{p}: a text does not name the part, its Deployment and its namespace")
        return out

    want = {p["name"]: (p["deployment"], "krateo-system", p["title"]) for p in parts}
    check(len(want) >= 4 and not part_faults(base, want), f"one alert per default part, {sorted(want)} ({part_faults(base, want)})")
    rule = {k: base[f"{PART}-{parts[0]['name']}"]["spec"].get(k) for k in ("severity", "metricRef", "aggregation", "threshold", "thresholdType", "interval", "consecutiveWindows", "groupBy", "opensIncident")}
    check(rule == {"severity": "Critical", "metricRef": {"name": "k8s-deployment-available"}, "aggregation": "max", "threshold": 1, "thresholdType": "below", "interval": "1m",
                   "consecutiveWindows": 10, "groupBy": None, "opensIncident": True}, f"Critical, fewer than 1 available pod in ten 1-minute windows, one series, an incident ({rule})")
    rb = base[f"{PART}-{parts[0]['name']}"]["spec"]
    check("deleted" in rb["runbook"] and "OK alone does not prove" in rb["runbook"] and "deleted" in rb["description"], "the texts say that a deleted Deployment raises no alarm")
    own = [{"name": "shop", "title": "The shop", "deployment": "web", "namespace": "shop-1"}, {"name": "plain", "deployment": "plain-app"}]
    got = alerts(root, *js("platformParts", own))
    faults = part_faults(got, {"shop": ("web", "shop-1", "The shop"), "plain": ("plain-app", "krateo-system", "plain")})
    others = {n for n in base if not n.startswith(PART)}
    check(not faults and set(got) - others == {f"{PART}-shop", f"{PART}-plain"} and all(got[n] == base[n] for n in others), f"an own list replaces the defaults, with a namespace of its own, and changes nothing else ({faults})")
    for label, args in (("an empty list", js("platformParts", [])), ("disabled with the entry's name", js("disabled", [PART]))):
        check(set(alerts(root, *args)) == others, f"{label} renders none of them")
    off = [f"{PART}-{parts[0]['name']}", f"{PART}-{parts[-1]['name']}"]
    for label, names in (("one part", off[:1]), ("two parts", off), ("every part", [f"{PART}-{p}" for p in want])):
        got = alerts(root, *js("disabled", names))
        check(set(got) == set(base) - set(names) and all(got[n] == base[n] for n in got), f"disabled with the alert names of {label} leaves out exactly those, and the rest is unchanged ({len(base) - len(got)} fewer)")
    got = alerts(root, *js("platformParts", own), *js("disabled", [f"{PART}-shop"]))
    check(set(got) - others == {f"{PART}-plain"}, "a part of an own list can be switched off alone")
    for label, args in (("a part that does not exist", js("disabled", [f"{PART}-nowhere"])), ("a default part that the own list does not have", [*js("platformParts", own), *js("disabled", off[:1])]),
                        ("the part's short name", js("disabled", [parts[0]["name"]]))):
        check(refused(root, "matches no alert in defaultAlerts.alerts", *args), f"disabled with {label} is refused")
    check(refused(root, "is listed twice", *js("platformParts", [own[0], own[0]])), "a part listed twice is refused")
    clash = extra(f"{PART}-shop")
    check(refused(root, "already the name of a default alert", *js("platformParts", own), *js("extraAlerts", [clash])), "an extra alert with the name of a part's alert is refused")
    check(refused(root, "already the name of another alert", *js("platformParts", own), *js("alerts", [next(a for a in written if a["name"] == PART), clash])), "a part whose alert would take another alert's name is refused")
    for label, bad_part in (("no deployment", {"name": "x"}), ("an unknown key", {**own[1], "container": "x"}), ("a name with a capital", {**own[1], "name": "Shop"}), ("braces in the title", {**own[1], "title": "{{x}}"})):
        check(helm(root, *js("platformParts", [bad_part])).returncode != 0, f"refused: {label}")
    check(not [n for n in alerts(root, *js("alerts", [extra("x-only")])) if n.startswith(PART)], "an own alerts list without the entry has none of them")
    entry = next(a for a in written if a["name"] == PART)
    got = alerts(root, *js("alerts", [extra("x-only")]), *js("extraAlerts", [{**entry, "name": "x-part"}]))
    check({n for n in got if n.startswith("x-part")} == {f"x-part-{p}" for p in want} and all(d["spec"]["labels"]["k8s.deployment.name"] == want[n[7:]][0] for n, d in got.items() if n.startswith("x-part")),
          "the same entry in extraAlerts renders per part too")
    bound = {**entry, "name": "x-part", "labels": {**entry["labels"], "k8s.cluster.name": "one"}}
    got = alerts(root, *js("disabled", [PART]), *js("extraAlerts", [bound]))
    check(set(got) - others == {f"x-part-{p}" for p in want} and all(d["spec"]["labels"].get("k8s.cluster.name") == "one" for n, d in got.items() if n.startswith("x-part")),
          "in extraAlerts under another name, with a label for the cluster, it takes the default's place, as docs/alerts.md says")
    with tempfile.TemporaryDirectory() as tmp:
        changed = pathlib.Path(tmp) / "changed"
        shutil.copytree(root / CHART, changed / CHART)
        tpl = changed / CHART / "templates" / "default-alerts.yaml"
        text = tpl.read_text()
        for what, old, new in (("forgets the labels", "($one.labels | default dict)", "dict"), ("renders the entry once", "{{- range $e := $written }}\n{{- if $e.perPlatformPart }}", "{{- range $e := $written }}\n{{- if false }}")):
            check(text.count(old) == 1, f"the template has the place once ({what})")
            tpl.write_text(text.replace(old, new))
            check(bool(part_faults(alerts(changed), want)), f"counter-test: a template that {what} is found")
        old = "(not (has $name ($.Values.defaultAlerts.disabled | default list)))"
        check(text.count(old) == 1, "the template has the place once (ignores a part that is switched off)")
        tpl.write_text(text.replace(old, "true"))
        check(off[0] in alerts(changed, *js("disabled", off[:1])), "counter-test: a template that ignores a part that is switched off is found")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
