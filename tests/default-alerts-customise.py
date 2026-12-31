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

CHART = "charts/krateo-observability"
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
    everything = ["--set", "defaultAlerts.extended=true", "--set", "defaultAlerts.sessionRelay.enabled=true", "--set", "defaultAlerts.gates.gatewayRejectsMetric=true", "--set", "defaultAlerts.gates.gatewayWarningsMetric=true", "--set", "defaultAlerts.gates.postgresBackupCheck=true", "--set", "defaultAlerts.gates.certificateAuthorities=true", "--set", "defaultAlerts.gates.authnRunningLine=true", "--set", "defaultAlerts.gates.authnCertificateTimeouts=true", "--set", "defaultAlerts.gates.nightlyReview=true"]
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

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
