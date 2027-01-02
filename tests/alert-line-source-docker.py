#!/usr/bin/env python3
"""Each log alert reads the lines of the program it is about, and no other row with the same text (0.1.137).

An alert that looks for one program's own line says which program, in which namespace, and that the line was read from a container's log file
(%COLLECTED_LINE%, %OWN_...% in values.yaml; templates/default-alerts.yaml fills them). For every such alert, in ClickHouse:
  1. the program's own lines work as before: they set the alert off, or keep a "nothing arrives" alert quiet;
  2. the same lines sent over OTLP (they have a scope name), with the collector's mark for a sender it could not verify, or from another
     container (where the alert names one) do neither;
  3. control: without the condition those lines do.
And: a certificate that is good in one namespace does not cover the same address in another; a line dated ahead of now is not the newest; names that
follow a release's name; the namespace of krateo-alert-provider; a refused composition is left out only beside its own namespace's error lines.
The alerts on events and objects count only the cluster collector's rows (%API_ROW%): 1 to 3 for an event and for a CompositionDefinition.
A new alert that reads one program's line has to be added to LINES, one that searches every program's lines to ANY_PROGRAM.

Run: python3 tests/alert-line-source-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import copy
import datetime as dt
import importlib.util
import json
import pathlib
import re
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import line_source  # noqa: E402

spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

NS = da.NS
GATES = ("postgresBackupCheck", "certificateAuthorities", "authnRunningLine", "authnCertificateTimeouts", "nightlyReview", "controlPlaneRollback", "usageNotWritten")
ALL = [x for g in GATES for x in ("--set", f"defaultAlerts.gates.{g}=true")] + ["--set", "defaultAlerts.sessionRelay.enabled=true", "--set", "defaultAlerts.extended=true"]
FILELOG = "ResourceAttributes['telemetry.source'] = ''"
HOUR, DAY = 60, 24 * 60
CONTROLLER = "widgets-v1-controller"
SDK_LINES = [json.loads(x) for x in (HERE / "fixtures/otel-export-error-lines.jsonl").read_text().splitlines()]  # as the program wrote them
# these look for a text in the lines of any program, or read another table: no program to name
ANY_PROGRAM = {"sre-krateo-composition-reconcile-error", "sre-app-panic", "sre-app-out-of-memory", "sre-certificate-expiry-warning", "sre-rbac-denied-burst", "sre-upstream-timeouts",
               "sre-maintenance-window-open-too-long", "sre-audit-page-table-behind", "sre-audit-page-table-doubled", "sre-audit-page-check-stopped"}


def line(minutes, service, body, ns=NS, container=None, **attributes):
    """One line of a container's log file, `minutes` ago (a negative number: ahead of now)."""
    container = container or line_source.container(service)
    r = da.log_row(dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes), body, service)
    r["ResourceAttributes"].update({"k8s.namespace.name": ns, "k8s.pod.name": f"{service}-7d9f-x", "k8s.container.name": container, **attributes})
    r["LogAttributes"] = {"log.file.path": f"/var/log/pods/{ns}_{service}-7d9f-x_11111111-2222-3333-4444-555555555555/{container}/0.log"}
    return r


def ordinary():
    """Three hours of any program's lines: the gate alerts count rows, and 'nothing arrives' asks whether other lines do."""
    return [line(m, "svc", {"level": "info", "msg": "listening"}) for m in range(1, 180, 5)]


def every(first, last, step, make):
    out, m = [], first
    while m >= last - 1e-9:
        out.append(make(m))
        m -= step
    return out


def cert(minutes, days=60, **kw):
    over = {k: kw.pop(k) for k in ("name_match", "result", "address") if k in kw}
    body = {"event": "krateo.certificate.probe", "address": "app.example.com:443", "result": "ok", "days_left": days, "name_match": True, "chain_valid": True, **over}
    return line(minutes, "krateo-certificate-probe", body, **kw)


def run(minutes, **kw):
    return line(minutes, "krateo-certificate-probe", {"event": "krateo.certificate.probe.run", "result": "success", "checked": 1, "failed": 0}, **kw)


def authority(minutes, days, result="ok"):
    body = {"event": "krateo.certificate.probe.authority", "configmap": "made-up-ca", "key": "ca.crt", "result": result}
    return line(minutes, "krateo-certificate-probe", {**body, **({"fingerprint": "aaaaaaaaaaaa", "days_left": days, "used": True} if result == "ok" else {"reason": "missing"})})


def authn(minutes, thumbprint="a" * 16, service="authn", **kw):
    return line(minutes, service, {"level": "info", "service": "authn", "version": "1.2.3", "kid": "key-1", "keyThumbprint": thumbprint, "message": "authn is running"}, **kw)


def controller(minutes, msg, **over):
    kw = {k: over.pop(k) for k in ("ns", "container") if k in over}
    return line(minutes, CONTROLLER, {"level": "ERROR", "msg": msg, "service": "composition-dynamic-controller", "kind": "Widget", "name": "comp-a", "namespace": "team-a", **over}, **kw)


def refused(minutes, **kw):
    return controller(minutes, "composition refused", level="INFO", reason="TemplateRefused", **kw)


def observe(minutes, **kw):
    return controller(minutes, "Cannot observe external resource", err="made up", **kw)


def vendor():
    return every(14.5, 0.2, 0.6, lambda m: line(m, "made-up-controller", {"level": "error", "service": "rest-dynamic-controller", "msg": "Cannot observe external resource", "err": "unexpected status: 503"}))


def usage(minutes, msg):
    return line(minutes, "krateo-llm-usage-writer", {"level": "error", "msg": msg, "component": "krateo-llm-usage-writer", "part": "current", "window_start": "2026-12-21T10:00:00Z"})


def review(minutes, state="Completed", sources="[]"):
    return line(minutes, "nightly-review", {"level": "INFO", "msg": f"[run] {state}: 0 proposed, 1 deduped, 0 already decided, 0 superseded, 0 unresolved target(s), degraded={sources}"})


def crash(minutes):
    """A crash report of an assistant as the node collector stores it (otel-collector-daemonset 0.1.73): the text is gone, the row names the words the alerts look for."""
    r = line(minutes, "kagent", 'text not stored, not a JSON line; it contains "panic: "', ns="agents")
    r["LogAttributes"]["krateo.not_stored"] = "not a JSON line"
    return r


def script(minutes, pod="check-0a1b2c3d4e5f-verify-1766800000", ns="other-checks", why="namespace not configured", path=True):
    """A line of a check script as the node collector stores it (otel-collector-daemonset 0.1.72): the text is gone, the mark says why. A tenant shipper's row has no path."""
    r = line(minutes, "check", "text not stored, namespace not configured", ns=ns, **{"k8s.pod.name": pod})
    r["LogAttributes"] = {"log.iostream": "stdout", "krateo.not_stored": why, **(r["LogAttributes"] if path else {})}
    return r


def stalled(**kw):
    return every(14.5, 0.5, 2, lambda m: line(m, "krateo-alert-provider", {"level": "INFO", "msg": "External resource is up to date"}, **kw))


# alert -> (what the program's own lines do, the lines that decide, other lines that stay as they are)
RAISE, QUIET = "set it off", "keep it quiet"
LINES = {
    "sre-alert-provider-stalled": (QUIET, stalled, None),
    "sre-krateo-composition-refused": (RAISE, lambda: every(8.2, 0.2, 1, refused), None),
    "sre-krateo-composition-observe-failure": (RAISE, lambda: every(8.2, 0.2, 1, observe), None),
    "sre-krateo-provider-connection-failure": (RAISE, lambda: every(8.2, 0.2, 1, lambda m: controller(m, "Cannot connect to provider", err="made up")), None),
    "sre-rest-controller-vendor-5xx": (RAISE, vendor, None),
    "sre-rest-controller-vendor-5xx-persistent": (RAISE, vendor, None),
    "sre-postgres-backup-bad": (RAISE, lambda: [line(5, "krateo-postgres-backup-check", {"event": "krateo.postgres.backup.check", "result": "stale"})], None),
    "sre-postgres-backup-check-silent": (QUIET, lambda: [line(60, "krateo-postgres-backup-check", {"event": "krateo.postgres.backup.run", "result": "success"})], None),
    "sre-certificate-expires-soon": (RAISE, lambda: [cert(2 * HOUR, 2)], None),
    "sre-certificate-expires-very-soon": (RAISE, lambda: [cert(2 * HOUR, 2)], None),
    "sre-certificate-wrong-name-or-chain": (RAISE, lambda: [cert(2 * HOUR, name_match=False)], None),
    "sre-certificate-not-served": (RAISE, lambda: [cert(8 * HOUR, result="failed"), cert(2 * HOUR, result="failed")], None),
    "sre-certificate-probe-not-running": (QUIET, lambda: [run(2 * HOUR)], lambda: [run(3 * DAY)]),
    "sre-certificate-authority-expires-soon": (RAISE, lambda: [authority(5, 10)], None),
    "sre-certificate-authority-expires-very-soon": (RAISE, lambda: [authority(5, 10)], None),
    "sre-certificate-authority-not-readable": (RAISE, lambda: [authority(20, 0, "failed"), run(5)], None),
    "sre-gateway-config-rejected": (RAISE, lambda: [line(5, "agentgateway", {"level": "error", "msg": "ADS: ACK ERROR"})], None),
    "sre-gateway-config-skipped": (RAISE, lambda: [line(5, "agentgateway", {"level": "warn", "msg": "ADS: CONFIG WARNING", "message": [{"key": "policy/made-up", "warn": "made up"}]})], None),
    "sre-snowplow-object-not-refreshed": (RAISE, lambda: [line(5, "snowplow", {"level": "WARN", "msg": "cache.store.repair_unsupported"})], None),
    "sre-snowplow-memory-full": (RAISE, lambda: [line(m, "snowplow", {"level": "WARN", "msg": "cache.memory.full", "evicted_watched": 5}) for m in (1, 6, 11)], None),
    "sre-incident-checks-unknown": (RAISE, lambda: [line(5, "incident-provider", {"level": "info", "msg": "made up", "reason": "ChecksUnknown"})], None),
    "sre-assistant-crashed": (RAISE, lambda: [crash(5)], None),
    "sre-check-scripts-namespace-differs": (RAISE, lambda: [script(5)], None),
    "sre-alert-refused": (RAISE, lambda: [line(5, "krateo-alert-provider", {"level": "INFO", "msg": "[reconciler] Alert krateo-system/made-up refused: made up"})], None),
    "sre-audit-export-failing": (RAISE, lambda: [line(10, "snowplow", saved) for saved in SDK_LINES if "/v1/logs" in saved["err"]], None),
    "sre-audit-queue-not-sent": (RAISE, lambda: [line(10, "snowplow", {"level": "WARN", "msg": "audit queue: records could not be sent before shutdown"})], None),
    "sre-audit-retention-too-short": (RAISE, lambda: [line(10, "krateo-observability-clickhouse-schema", "schema: WARN table default.krateo_audit: expiry too short: found: made up", container="apply")], None),
    "sre-export-records-not-delivered": (RAISE, lambda: [line(10, "krateo-otel-export", {"level": "error", "msg": "queue volume is full, the collector starts when there is room", "free": 0, "needed": 67108864}, container="queue-file-check")], None),
    "sre-authn-not-running": (QUIET, lambda: [authn(10)], None),
    "sre-authn-signing-key-changed": (RAISE, lambda: [authn(m, "b" * 16) for m in (5, 65)], lambda: [authn(m) for m in range(125, 6 * DAY, HOUR)]),
    "sre-authn-certificates-not-issued": (RAISE, lambda: [line(3, "authn", {"level": "warn", "service": "authn", "message": "certificate not issued in time"})], None),
    "sre-authn-certificates-delayed": (RAISE, lambda: [line(3, "authn", {"level": "warn", "service": "authn", "message": "certificate not issued in time"})], None),
    "sre-nightly-review-partial": (RAISE, lambda: [review(60, "PartiallyCompleted", "['kubernetes']")], None),
    "sre-nightly-review-not-running": (QUIET, lambda: [review(60)], lambda: [line(30 * HOUR, "svc", {"level": "info", "msg": "listening"})]),
    "sre-llm-usage-not-accepted": (RAISE, lambda: every(35.5, 0.5, 5, lambda m: usage(m, "usage not accepted")), None),
    "sre-llm-usage-record-refused": (RAISE, lambda: [usage(5, "usage record refused")], None),
    "sre-session-relay-permissions-unhealthy": (RAISE, lambda: [line(m, "krateo-llm-relay", {"level": "ERROR", "event": "relay.permissions.unhealthy", "reason": "too_old", "msg": "relay permissions"}) for m in (6, 1)], None),
    "sre-snowplow-credential-refused": (RAISE, lambda: [line(5, "snowplow", {"level": "WARN", "msg": "made up", "work_origin": "refresher", "err": {"status": 401, "deny_by": "apiserver"}})], None),
    "sre-kyverno-requests-dropped": (RAISE, lambda: [line(2, "kyverno-background-controller", "ERR made up > the number of updaterequests exceeds the threshold", ns="kyverno", container="controller")], None),
    "sre-control-plane-rollback-repeated": (RAISE, lambda: every(8.5, 0.5, 2, lambda m: line(m, "a", "INFO\tmade up\trolling back release", ns="tenant-a", container="syncer")), None),
    "sre-usage-not-written": (RAISE, lambda: every(28.5, 0.5, 2.5, lambda m: line(m, "cmp-usage-collector", {"level": "ERROR", "msg": "post failed; retried next poll", "logger": "child-reader", "tenant": "alpha"}, container="child-reader")), None),
    "sre-usage-window-lost": (RAISE, lambda: [line(5, "cmp-usage-collector", {"level": "ERROR", "msg": "window dropped after the late limit", "logger": "child-reader", "tenant": "alpha"}, container="child-reader")], None),
}


def changed(rows, scope=None, **attributes):
    out = copy.deepcopy(rows)
    for r in out:
        if scope:
            r["ScopeName"] = scope
        r["ResourceAttributes"].update(attributes)
    return out


def moved(rows, ns):
    """The same lines from a pod of another namespace."""
    out = changed(rows, **{"k8s.namespace.name": ns})
    for r in out:
        r["LogAttributes"]["log.file.path"] = r["LogAttributes"]["log.file.path"].replace(f"/{NS}_", f"/{ns}_")
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    tokens = line_source.tokens(root)
    collected = " AND " + tokens["%COLLECTED_LINE%"]
    values = yaml.safe_load((root / da.CHART / "values.yaml").read_text())["defaultAlerts"]["alerts"]
    texts = {a["name"]: a.get("where", "") + "".join((a.get(form) or {}).get("where", "") for form in ("fromContainerLogs", "fromMaintenanceSync")) for a in values}
    named = {n for n, w in texts.items() if "%COLLECTED_LINE%" in w}
    da.check(named == set(LINES), f"every alert on one program's line has its rows here ({sorted(named ^ set(LINES))})")
    rest = {n for n, w in texts.items() if FILELOG in w} - named
    da.check(rest == ANY_PROGRAM, f"the other alerts on container lines are the {len(ANY_PROGRAM)} named ({sorted(rest ^ ANY_PROGRAM)})")
    da.check(all(w.count("%COLLECTED_LINE%") >= w.count(FILELOG) for n, w in texts.items() if n in named), "in each of them every place that reads container lines has the condition")
    api = re.compile(r"ResourceAttributes\['telemetry\.source'\] = 'k8s-(?:events|objects)'")
    bare = sorted(n for n, w in texts.items() if len(api.findall(w)) != w.count("%API_ROW%"))
    da.check(not bare and sum("%API_ROW%" in w for w in texts.values()) >= 20, f"every place that reads events or objects has %API_ROW% ({bare})")
    alerts = da.render(root, *ALL)
    for label, got in (("container logs", alerts), ("no container logs", da.render(root, *ALL, "--set", "defaultAlerts.containerLogs=false"))):
        left = sorted(n for n, a in got.items() if re.search(r"%[A-Z_]+%", a.get("where") or ""))
        da.check(not left and max(len(a.get("where") or "") for a in got.values()) <= 9000, f"{label}: no token is left in a where, and none is too long ({left})")
    missing = sorted(set(LINES) - set(alerts))
    da.check(not missing, f"all {len(LINES)} render with every gate on ({missing})")
    if missing:
        sys.exit(1)

    with da.DB(root) as db:
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r"\nTTL [^\n]*", "", db.ddl))

        def red(name, rows, where=None):
            db.load(ordinary() + rows)
            n, a = db.count(where or alerts[name]["where"]), alerts[name]
            return n < a["threshold"] if a["thresholdType"] == "below" else n >= a["threshold"]

        def expect(name, label, rows, want, where=None):
            got = red(name, rows, where)
            da.check(got == want, f"{name}: {label}: {'red' if got else 'off'}, want {'red' if want else 'off'}")

        def without(name, condition):
            w = alerts[name]["where"].replace(condition, "")
            if w == alerts[name]["where"]:
                raise SystemExit(f"FAIL {name}: the where does not hold {condition}")
            return w

        def issued(rows):
            """authn's counter of issued certificates: with these two readings some pod got one, and only then the Medium certificate alert speaks."""
            da.ch(db.port, "TRUNCATE TABLE otel_metrics_sum")
            if rows:
                da.ch(db.port, "INSERT INTO otel_metrics_sum (ResourceAttributes, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value) VALUES " + ",".join(
                    f"(map('k8s.namespace.name', '{NS}'), 'authn', map('listener', 'public'), now() - 86400, now() - {60 * age}, 'authn.certificate.issued', {value})" for age, value in rows))

        for name, (what, own, others) in LINES.items():
            issued([(20, 5), (3, 6)] if name == "sre-authn-certificates-delayed" else [])
            works = what == RAISE
            fixed = others() if others else []
            expect(name, "no line of the program", fixed, not works)
            expect(name, f"the program's own lines {what}", own() + fixed, works)
            for label, how in (("the same lines sent over OTLP", {"scope": "example/library"}), ("the same lines with the mark", {"krateo.identity.unverified": "true"})):
                rows = changed(own(), **how) + fixed
                expect(name, label, rows, not works)
                expect(name, f"control: {label}, without the condition", rows, works, without(name, collected))
            for token, sql in tokens.items():
                if token.startswith("%OWN_") and token in texts[name]:
                    rows = changed(own(), **{"k8s.container.name": "web"}) + fixed
                    expect(name, "the same lines from another container", rows, not works)
                    expect(name, "control: the same, without the container", rows, works, without(name, " AND " + sql))

        # sre-audit-export-failing reads several sentences; each one with the program that writes it
        name = "sre-audit-export-failing"
        at_exit = [json.loads(x) for x in (HERE / "fixtures/audit-export-shutdown-lines.jsonl").read_text().splitlines()]      # text from the source, no real line yet
        for label, own in (("core-provider, stopped with records left", [line(10, "core-provider", at_exit[0])]),
                           ("a composition controller, stopped with records left", [line(10, "widgets-v1-controller", at_exit[1])]),
                           ("a composition controller", [controller(10, "audit records are not reaching the OTLP endpoint", error="made up")]),
                           ("authn", [line(10, "authn", {"level": "error", "service": "authn", "signal": "audit", "message": "OTLP export failed"})]),
                           ("authn, its queue was full", [line(10, "authn", {"level": "error", "service": "authn", "signal": "audit", "recordsDropped": 3, "message": "audit records dropped: the export queue was full"})])):
            expect(name, f"the line of {label}", own, True)
            expect(name, f"the line of {label}, sent over OTLP", changed(own, scope="example/library"), False)
        plain = [json.loads(x) for x in (HERE / "fixtures/rest-controller-export-lines.jsonl").read_text().splitlines()]      # as the programs wrote them
        plain += [json.loads(x) for x in (HERE / "fixtures/rest-controller-export-forms.jsonl").read_text().splitlines()]      # made from the source
        bare = lambda x, **kw: line(10, "widgets-v1-controller", x["line"], **{"container.image.name": x["image"]}, **kw)
        for x in plain:
            own = x.get("want", x["image"].endswith("/rest-dynamic-controller"))
            expect(name, f"the plain line {x['line'][20:60]} of {x['image'].split('/')[-1]}", [bare(x)], own)
            expect(name, f"the plain line {x['line'][20:60]} of {x['image'].split('/')[-1]}, sent over OTLP", changed([bare(x)], scope="example/library"), False)
        expect(name, "the lines about /v1/traces of the same program", [line(10, "snowplow", x) for x in SDK_LINES if "/v1/traces" in x["err"]], False)
        expect(name, "the line of a stopped program, from another container", [line(10, "web", at_exit[0])], False)
        issued([])

        # the check scripts' namespace
        name = "sre-check-scripts-namespace-differs"
        expect(name, "a script in the right namespace", [script(5, why="script")], False)
        expect(name, "control: with the other mark in the condition that one fires", [script(5, why="script")], True, alerts[name]["where"].replace("'namespace not configured'", "'script'"))
        expect(name, "a tenant shipper's row, without the path of a log file", [script(5, path=False)], True)
        expect(name, "a line of any program that quotes the text", [line(5, "svc", {"msg": "text not stored, namespace not configured"})], False)
        rows = [script(m, pod) for m, pod in ((5, "apply-" + "0a1b2c3d" * 4), (6, "apply-" + "0a1b2c3d" * 4), (7, "check-0a-verify-1"))] + [script(9, "check-0b-verify-1", ns="tenant-a"), script(9, why="script", ns="right")]
        db.load(ordinary() + rows)
        q = re.search(r"(SELECT .*? LIMIT 100) \.", alerts[name]["runbook"])
        got = [json.loads(x) for x in da.ch(db.port, q[1] + " FORMAT JSONEachRow").splitlines()] if q else []
        da.check([(r["namespace"], int(r["pods"]), int(r["lines"])) for r in got] == [("other-checks", 2, 3), ("tenant-a", 1, 1)], f"{name}: the runbook's query counts pods and lines for each namespace: {got}")

        # events and objects
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        event = {"type": "ADDED", "object": {"type": "Warning", "reason": "Evicted", "message": "made up", "involvedObject": {"kind": "Pod", "namespace": "team-a", "name": "web-0"}}}
        failed = [da.row(now - dt.timedelta(minutes=m), "alpha", da.ready("False", "Unavailable")) for m in (2.5, 7.5, 12.5)]
        for name, rows in (("sre-pod-evicted", [da.log_row(now - dt.timedelta(minutes=m), event, "", "k8s-events") for m in range(1, 14)]), ("sre-krateo-definition-not-ready", failed)):
            open_where = without(name, " AND " + tokens["%API_ROW%"])
            expect(name, "the cluster collector's rows", rows, True)
            for label, other in (("sent over OTLP", changed(rows, "example/library")), ("with the mark", changed(rows, **{"krateo.identity.unverified": "true"})),
                                 ("read from a log file", [{**r, "LogAttributes": {**r["LogAttributes"], "log.file.path": "/var/log/pods/made-up/0.log"}} for r in rows])):
                expect(name, f"the same rows {label}", other, False)
                expect(name, f"control: the same rows {label}, without the condition", other, True, open_where)

        # names that follow the release's name
        run_alert, key = "sre-authn-not-running", "sre-authn-signing-key-changed"
        for label, kw, seen in (("the release has a hashed name", {"service": "authn-1a2b3c"}, True), ("a prefix in front", {"service": "main-authn"}, True),
                                ("a container of another name, the chart's label", {"service": "sign-in", "helm.sh/chart": "authn-0.110.0"}, True),
                                ("a container of another name, no label", {"service": "sign-in"}, False), ("a name that only begins like it", {"service": "authnx"}, False)):
            expect(run_alert, label, [authn(10, **kw)], not seen)
            expect(key, label, [authn(m, "b" * 16, **kw) for m in (5, 65)] + [authn(m, **kw) for m in range(125, 6 * DAY, HOUR)], seen)
        first = changed(every(35.5, 0.5, 5, lambda m: usage(m, "usage not accepted")), **{"k8s.container.name": "ensure-view"})
        expect("sre-llm-usage-not-accepted", "the lines of the usage writer's first container (ClickHouse gives no answer)", first, True)
        for container, seen in (("controller", True), ("a-v1-0-0-controller", True), ("controller-metrics", False), ("mycontroller", False)):
            expect("sre-krateo-composition-refused", f"container {container}", every(8.2, 0.2, 1, lambda m: refused(m, container=container)), seen)

        # one address, two namespaces; a line dated ahead of now
        for name, bad in (("sre-certificate-expires-soon", [cert(2 * HOUR, 2)]), ("sre-certificate-expires-very-soon", [cert(2 * HOUR, 2)]),
                          ("sre-certificate-wrong-name-or-chain", [cert(2 * HOUR, name_match=False)]), ("sre-certificate-not-served", [cert(8 * HOUR, result="failed"), cert(2 * HOUR, result="failed")])):
            together = alerts[name]["where"].replace(", " + tokens["%LOG_NAMESPACE%"] + " AS n", "").replace("GROUP BY a, n)", "GROUP BY a)")
            expect(name, "a newer good line of its own namespace ends it", bad + [cert(HOUR)], False)
            expect(name, "a newer good line of another namespace does not", bad + [cert(HOUR, ns="team-b")], True)
            expect(name, "control: judged together it does", bad + [cert(HOUR, ns="team-b")], False, together)
            expect(name, "a bad line of another namespace counts too, beside a good one here", [cert(HOUR)] + moved(bad, "team-b"), True)
            expect(name, "a good line dated 2 minutes ahead (a clock that runs fast) ends it", bad + [cert(-2)], False)
            expect(name, "a good line dated 20 minutes ahead does not", bad + [cert(-20)], True)
            expect(name, "control: without the condition it does", bad + [cert(-20)], False, without(name, collected))

        # krateo-alert-provider in its namespace
        name = "sre-alert-provider-stalled"
        expect(name, "only another namespace's alert-provider writes", stalled(ns="team-b"), True)
        expect(name, "defaultAlerts.alertProvider.namespace names that one", stalled(ns="team-b"), False, da.render(root, "--set", "defaultAlerts.alertProvider.namespace=team-b")[name]["where"])

        # a refused composition is left out beside the error lines of its own controller only
        name = "sre-krateo-composition-observe-failure"
        errors = every(8.2, 0.2, 1, observe)
        expect(name, "the refusal lines of the same controller", errors + every(8, 0.2, 1, refused), False)
        expect(name, "the same refusal lines from another namespace", errors + every(8, 0.2, 1, lambda m: refused(m, ns="team-b")), True)
        expect(name, "the same refusal lines sent over OTLP", errors + changed(every(8, 0.2, 1, refused), "example/library"), True)
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
