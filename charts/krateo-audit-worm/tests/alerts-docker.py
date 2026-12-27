#!/usr/bin/env python3
"""Every Alert of krateo-audit-worm, EXECUTED: its rendered `where` run in a real ClickHouse over planted otel_logs rows, the way HyperDX runs an alert,

    SELECT count() FROM otel_logs WHERE Timestamp >= now() - INTERVAL <interval> AND (<where>)

and the count compared with the rendered threshold and type by HyperDX's rule: `above` fires at count >= threshold, `below` fires at count < threshold.
(A window with no rows is the value 0: an `above` Alert is quiet, a `below` one fires.)

The planted lines are the scripts' REAL output: the envelope comes from `emit` (seal/verify scripts, lib.sh) and `emit_line` (export scripts, export-lib.sh), run
inside the ClickHouse image, so a renamed key or event name turns this red. The few extra keys an Alert reads are built here and each is checked to still be in
the script that writes it.

For every rendered Alert, a case below: quiet, firing, the way back to quiet; a line just inside and just outside the gate's look-back; a line of another job or
another kind that must not count; and (for each Alert) no line at all. An Alert with no case fails the test, so nobody adds one without it.

Each condition of the log query is needed (namespace, scope, mark, time): each one is also taken out alone, as a control.

Run: python3 charts/krateo-audit-worm/tests/alerts-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time

import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import images  # noqa: E402  (one place that pulls the test images, with a second source for the ones that have it)

CHART = pathlib.Path(__file__).resolve().parents[1]
NAME = f"audit-alerts-{int(time.time())}"
FAILS = []
CACHE = {}


def check(cond, what):
    print(("PASS  " if cond else "FAIL  ") + what)
    if not cond:
        FAILS.append(what)


def helm(*args):
    out = subprocess.run(["helm", "template", "audit", str(CHART), "--namespace", "obs", *args], capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"helm template failed: {out.stderr}")
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def dk(*args, check_rc=True, stdin=None):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, input=stdin)
    if check_rc and r.returncode != 0:
        sys.exit(f"docker {' '.join(args[:3])} failed: {r.stderr}{r.stdout}")
    return r.stdout.strip()


def ch(q):
    return dk("exec", NAME, "clickhouse-client", "--user", "e2e", "--password", "e2e", "-q", q)


SIGNED = ["-f", str(CHART / "ci" / "signed-export-values.yaml"), "--set", "export.verify.enabled=true", "--set", "export.verify.credentials.existingSecret.name=audit-export-reader-keys"]
docs = helm(*SIGNED)
fullname = next(d["metadata"]["name"] for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-seal"))[: -len("-seal")]
alerts = {d["metadata"]["name"][len(fullname) + 1:]: d["spec"] for d in docs if d["kind"] == "Alert"}
SVC = next(d for d in docs if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["annotations"]["resource.opentelemetry.io/service.name"]
values = yaml.safe_load((CHART / "values.yaml").read_text())
MAX_AGE = values["export"]["alerting"]["maxAgeSeconds"]
WITHIN = values["export"]["verify"]["withinSeconds"]
LOOK_FAILED = {"1h": 3600, "6h": 21600, "12h": 43200, "1d": 86400, "2d": 172800}[values["export"]["alerting"]["failedWindow"]]
SILENT = values["verify"]["silentAfterSeconds"]
DAY = 86400

tmp = pathlib.Path(tempfile.mkdtemp())
(tmp / "scripts").mkdir()
(tmp / "export").mkdir()
for d in docs:
    if d["kind"] == "ConfigMap" and d["metadata"]["name"] == f"{fullname}-scripts":
        for k, v in d["data"].items():
            (tmp / "scripts" / k).write_text(v)
    if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("export-scripts"):
        for k, v in d["data"].items():
            (tmp / "export" / k).write_text(v)

try:
    images.pull_images([f"{values['image']['repository']}:{values['image']['tag']}"])
    dk("run", "-d", "--name", NAME, "-e", "CLICKHOUSE_USER=e2e", "-e", "CLICKHOUSE_PASSWORD=e2e", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1",
       "-v", f"{tmp}/scripts:/scripts:ro", "-v", f"{tmp}/export:/export:ro", f"{values['image']['repository']}:{values['image']['tag']}")
    for _ in range(90):
        if subprocess.run(["docker", "exec", NAME, "clickhouse-client", "--user", "e2e", "--password", "e2e", "-q", "SELECT 1"], capture_output=True).returncode == 0:
            break
        time.sleep(1)
    DDL = ("CREATE TABLE otel_logs (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), SeverityNumber UInt8, "
           "ServiceName LowCardinality(String), Body String, ScopeName String, ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) "
           "ENGINE = MergeTree ORDER BY (ServiceName, Timestamp)")

    ENVV = ["-e", "CH_HOST=127.0.0.1", "-e", "CH_PORT=9000", "-e", "CH_DB=default", "-e", "CLICKHOUSE_USER=e2e", "-e", "CLICKHOUSE_PASSWORD=e2e"]

    def real(script):
        """One real line: `script` runs in the image with the scripts' own functions sourced."""
        if script not in CACHE:
            CACHE[script] = dk("exec", *ENVV, NAME, "sh", "-c", script)
            assert CACHE[script].startswith("{"), CACHE[script]
        return CACHE[script]

    def q(s):
        return "'" + s.replace("'", "'\\''") + "'"

    def job_line(service, status, event=None, extra=""):
        """emit() of lib.sh: the verifier's and the sealer's line."""
        ev = f"EVENT={event} " if event else ""
        return real(f". /scripts/lib.sh; {ev}emit {service} {status} ERROR 17 {q('t')} {q(extra)}")

    def verifier(status, mode="fast"):
        return job_line("krateo-audit-verifier", status, extra=f",'krateo.audit.verify.mode','{mode}'")

    def sealer(status, event="krateo.audit.checkpoint"):
        return job_line("krateo-audit-sealer", status, event)

    def local_line(service, status):
        return real(f". /scripts/lib.sh; emit_local {service} {status} ERROR 17 {q('t')} {q('')}")

    def export(result, reason="", extra="", event="krateo.audit.export"):
        """emit_line() of export-lib.sh: the export's and its verifier's line."""
        return real(f". /export/export-lib.sh; EVENT_NAME={event} emit_line INFO {result} {q(reason)} {q('t')} {q(extra)}")

    def ex_key(k, v):
        return f',"krateo.audit.export.{k}":"{v}"'

    # a key an Alert reads must still be written by the script that writes it (the extras above are built here)
    for fn, keys in (("export-produce.sh", ["days_exported", "unsigned_late_days"]),
                     ("export-verify.sh", ["verify.new_findings", "verify.late"])):
        text = (CHART / "files" / fn).read_text()
        for k in keys:
            check(f"krateo.audit.export.{k}" in text, f"{fn} still writes krateo.audit.export.{k}")

    def reset(heartbeat=True):
        ch("DROP TABLE IF EXISTS otel_logs")
        ch(DDL)
        if heartbeat:
            plant(60, "unrelated pipeline row", "somebody-else")

    def plant(ago, body, svc=None, ns="obs", scope="", unverified=False):
        """One row. `ago` below zero: dated in the future. ns, scope and unverified: the columns the conditions read."""
        svc = svc or SVC
        ra = f"map('k8s.namespace.name', '{ns}'" + (", 'krateo.identity.unverified', 'true')" if unverified else ")")
        ch(f"INSERT INTO otel_logs (Timestamp, ServiceName, ScopeName, ResourceAttributes, Body) VALUES (now64(9) - toIntervalSecond({int(ago)}), '{svc}', '{scope}', {ra}, '{body.replace(chr(39), chr(39) * 2)}')")

    def count(spec, where=None):
        assert spec["interval"] == "15m", spec["interval"]
        return int(ch(f"SELECT count() FROM otel_logs WHERE Timestamp >= now() - INTERVAL 15 MINUTE AND ({where or spec['where']})"))

    def fires(name, where=None):
        spec = alerts[name]
        n = count(spec, where)
        return n >= spec["threshold"] if spec["thresholdType"] == "above" else n < spec["threshold"]

    # ---- the cases. A state Alert: each (BAD, CLEAR) pair is a bad line and the healthy line of the SAME job that puts it back; LOOK is the gate's look-back in seconds;
    # OTHER lines alone must not fire it; KEEP lines, newer than a bad one, must not clear it. An absence Alert (below): GOOD keeps it quiet while younger than LOOK; OTHER must not.
    CASES = {}

    def state(name, look, pairs, other=(), keep=()):
        CASES[name] = {"kind": "state", "look": look, "pairs": pairs, "other": list(other), "keep": list(keep)}

    def absence(name, look, good, other=()):
        CASES[name] = {"kind": "absence", "look": look, "good": good, "other": list(other)}

    V_BAD = lambda s: (lambda: verifier(s))  # noqa: E731
    V_OK = lambda: verifier("ok")  # noqa: E731
    S_OK = lambda: sealer("ok")  # noqa: E731
    FULL_AGE = values["verify"]["full"]["maxAgeHours"] * 3600
    # A pass that ran past its budget (0.2.3) wrote status unknown with reason budget and complete 0: it is not tamper evidence (chain-not-ok must not ring for it), it must not count as a full pass
    # (the age stays that of the last COMPLETE one), and verifier-out-of-time is the one that reads it.
    BUDGET = lambda mode: job_line("krateo-audit-verifier", "unknown", extra=f",'krateo.audit.verify.mode','{mode}','krateo.audit.verify.unknown_reason','budget','krateo.audit.verify.complete','0'")  # noqa: E731
    # A clean hourly line must not clear what the daily full pass found: the full pair's KEEP line is a newer fast "ok".
    state("chain-not-ok", DAY, [(V_BAD("tampered"), V_OK),
                                (lambda: verifier("tampered", "full"), lambda: verifier("ok", "full"), FULL_AGE, [V_OK])],
          other=[lambda: sealer("head_detached"), V_BAD("checkpoint_key_unpinned"), lambda: BUDGET("fast"), lambda: BUDGET("full")], keep=[S_OK])
    state("verifier-out-of-time", DAY, [(lambda: BUDGET("fast"), V_OK), (lambda: BUDGET("full"), lambda: verifier("ok", "full"), FULL_AGE, [V_OK])],
          other=[V_BAD("tampered"), V_BAD("unknown"), V_BAD("unreadable"), S_OK], keep=[S_OK])
    state("checkpoint-invalid", DAY, [(V_BAD("checkpoint_invalid"), V_OK), (lambda: sealer("head_detached"), S_OK)],
          other=[V_BAD("tampered"), S_OK, V_OK, lambda: sealer("signer_unavailable")],
          # a run says "audit seal written" (ok) before it says what became of the head, and a warning of the signer says nothing about the head: neither puts a refusal back
          keep=[lambda: export("success", extra=ex_key("days_exported", 1)), lambda: sealer("ok", "krateo.audit.seal"), lambda: sealer("signer_unavailable"), lambda: sealer("head_race")])
    state("checkpoint-key-unpinned", DAY, [(V_BAD("checkpoint_key_unpinned"), V_OK)], other=[V_BAD("checkpoint_invalid"), S_OK], keep=[S_OK])
    state("signer-unavailable", DAY, [(V_BAD("signer_unavailable"), V_OK)], other=[V_BAD("checkpoint_invalid"), S_OK], keep=[S_OK])
    state("head-stale", DAY, [(V_BAD("stale_head"), V_OK), (V_BAD("anchor_overdue"), V_OK)], other=[V_BAD("signer_unavailable"), S_OK], keep=[S_OK])
    def timeout_line(service):
        """The line a query past its time limit leaves (0.2.3): store_unreachable with the timeout attributes, built by the script's own functions."""
        return real(f". /scripts/lib.sh; CH_QUERY_TIMEOUT=120; emit_local {service} store_unreachable ERROR 17 {q('t')} {q('a time limit ended a query')} "
                    f"\"$(timeout_attrs 'Code: 159. DB::Exception: Timeout exceeded: elapsed 120.1 seconds, maximum: 120. krateo_audit_worm (TIMEOUT_EXCEEDED)')\"")

    state("store-unreachable", DAY, [(lambda: local_line("krateo-audit-verifier", "store_unreachable"), V_OK), (lambda: local_line("krateo-audit-sealer", "store_unreachable"), S_OK),
                                     (lambda: timeout_line("krateo-audit-verifier"), V_OK), (lambda: timeout_line("krateo-audit-sealer"), S_OK)],
          other=[V_BAD("tampered")], keep=[])
    _t = json.loads(timeout_line("krateo-audit-verifier"))["attributes"]
    check(_t.get("krateo.audit.timeout") == "true" and _t.get("krateo.audit.timeout.code") == "159" and _t.get("krateo.audit.timeout.name") == "TIMEOUT_EXCEEDED"
          and _t.get("krateo.audit.timeout.table") == "krateo_audit_worm" and _t.get("krateo.audit.timeout.seconds") == "120",
          f"a timeout line is one parseable line with the code, the name, the table and the limit: {_t}")
    absence("verifier-silent", SILENT, V_OK, other=[S_OK, lambda: export("success", extra=ex_key("days_exported", 1)), lambda: verifier("ok", "full")])
    # unreadable is its own status: per mode, cleared by a newer clean line of the same mode; a tampered line or the sealer's lines do not fire it.
    state("chain-unreadable", DAY, [(V_BAD("unreadable"), V_OK), (lambda: verifier("unreadable", "full"), lambda: verifier("ok", "full"), FULL_AGE, [V_OK])],
          other=[V_BAD("tampered"), lambda: sealer("seal_not_unique")], keep=[S_OK])
    # The sealer's own failed checks; a newer healthy sealer line puts it back; a race it lost (a warning) is not one.
    state("sealer-error", DAY, [(lambda: sealer("seal_not_unique", "krateo.audit.seal"), S_OK), (lambda: sealer("seal_not_written", "krateo.audit.seal"), S_OK)],
          other=[lambda: sealer("seal_race", "krateo.audit.seal"), lambda: sealer("seal_unguarded", "krateo.audit.seal"), V_BAD("seal_not_unique")], keep=[V_OK])
    # A clean FULL line keeps it quiet; a fast one, a full one with the chain not ok, and the sealer's do not.
    absence("verifier-full-pass-stale", FULL_AGE, lambda: verifier("ok", "full"), other=[V_OK, lambda: verifier("tampered", "full"), S_OK, lambda: BUDGET("full")])
    FAILED = lambda: export("failed", "store_unreachable")  # noqa: E731
    OKRUN = lambda: export("success", extra=ex_key("days_exported", 0))  # noqa: E731
    state("export-failed", LOOK_FAILED, [(FAILED, OKRUN)], other=[V_BAD("tampered"), OKRUN], keep=[V_OK])
    state("export-object-differs", LOOK_FAILED, [(lambda: export("failed", "object_differs"), OKRUN)], other=[FAILED, lambda: export("failed", "store_denied")], keep=[V_OK])
    state("export-unsigned", LOOK_FAILED, [(lambda: export("success", extra=ex_key("unsigned_late_days", 2)), lambda: export("success", extra=ex_key("unsigned_late_days", 0)))],
          other=[lambda: export("success", extra=ex_key("unsigned_late_days", 0))], keep=[V_OK])
    EV = "krateo.audit.export.verify"
    state("export-verify-findings", LOOK_FAILED, [(lambda: export("success", extra=ex_key("verify.new_findings", 2), event=EV), lambda: export("success", extra=ex_key("verify.new_findings", 0), event=EV))],
          other=[lambda: export("success", extra=ex_key("verify.new_findings", 2)), lambda: export("success", extra=ex_key("verify.new_findings", 0), event=EV)], keep=[V_OK])
    state("export-unverified", LOOK_FAILED, [(lambda: export("success", extra=ex_key("verify.late", 3), event=EV), lambda: export("success", extra=ex_key("verify.late", 0), event=EV))],
          other=[lambda: export("success", extra=ex_key("verify.late", 3))], keep=[V_OK])
    absence("export-stale", MAX_AGE, lambda: export("success", extra=ex_key("days_exported", 1)),
            other=[lambda: export("success", extra=ex_key("days_exported", 0)), FAILED])
    absence("export-verifier-stale", WITHIN, lambda: export("success", event=EV), other=[lambda: export("success"), V_OK])

    # ---- the compare's Alerts (0.2.8). The lines are the scripts' own: emit (the database's line, with the event name) for the statuses, and compare.sh ITSELF run in the image for the
    # two lines a missing and a refused login leave (no login: user and password empty; refused: a password the server does not know).
    CMP = values["compare"]
    EVC = "krateo.audit.compare"
    CYC = (int(CMP["cycleDays"]) + 1) * DAY
    UH = int(CMP["unhealthyAfterSeconds"])
    cmp_line = lambda status, mode="fast": job_line("krateo-audit-comparer", status, event=EVC, extra=f",'krateo.audit.compare.mode','{mode}'")  # noqa: E731

    def cmp_run(mode, user, pw):
        key = ("compare.sh", mode, user, pw)
        if key not in CACHE:
            out = dk("exec", "-e", "CH_HOST=127.0.0.1", "-e", "CH_PORT=9000", "-e", "CH_DB=default", "-e", "CH_QUERY_TIMEOUT=60", "-e", f"COMPARE_MODE={mode}",
                     "-e", f"CLICKHOUSE_USER={user}", "-e", f"CLICKHOUSE_PASSWORD={pw}", NAME, "sh", "-c", "mkdir -p /work && sh /scripts/compare.sh; true")
            assert out.startswith("{") and "\n" not in out, out
            CACHE[key] = out
        return CACHE[key]

    NOLOGIN = lambda mode="fast": cmp_run(mode, "", "")  # noqa: E731
    REFUSED = lambda mode="fast": cmp_run(mode, "e2e", "not-the-password")  # noqa: E731
    CM_OK = lambda mode: (lambda: cmp_line("ok", mode))  # noqa: E731
    QUOTE_TEXT = lambda: "the status compare_mismatch of the event krateo.audit.compare, only quoted in a plain text row"  # noqa: E731
    OTHER_EVENT = lambda status, mode="fast": job_line("krateo-audit-verifier", status, extra=f",'krateo.audit.compare.mode','{mode}'")  # noqa: E731
    for what, line, status in (("no login", NOLOGIN(), "compare_not_permitted"), ("a refused login", REFUSED(), "compare_not_permitted"), ("a mismatch line", cmp_line("compare_mismatch"), "compare_mismatch")):
        a = json.loads(line)["attributes"]
        check(a.get("event.name") == EVC and a.get("krateo.audit.status") == status and a.get("krateo.audit.compare.mode") == "fast" and a.get("service.name") == "krateo-audit-comparer",
              f"the real line of {what}: event, status, mode and service as the compare Alerts read them: {a}")
    check(json.loads(REFUSED())["attributes"].get("krateo.audit.compare.code") == "516" and "refused" in json.loads(REFUSED())["body"], "the real line of a refused login says so (code 516)")
    state("compare-mismatch", CYC,
          [(lambda: cmp_line("compare_mismatch", "fast"), CM_OK("full")), (lambda: cmp_line("compare_mismatch", "night"), CM_OK("full")), (lambda: cmp_line("compare_mismatch", "full"), CM_OK("full"))],
          other=[CM_OK("full"), CM_OK("fast"), lambda: NOLOGIN(), lambda: cmp_line("compare_duplicates"), QUOTE_TEXT, lambda: OTHER_EVENT("compare_mismatch")],
          keep=[CM_OK("fast"), CM_OK("night"), lambda: NOLOGIN("night"), lambda: cmp_line("compare_nothing_to_compare", "full"), lambda: cmp_line("compare_timeout", "full"), lambda: OTHER_EVENT("ok", "full")])
    absence("compare-silent", int(CMP["silentAfterSeconds"]), CM_OK("fast"),
            other=[CM_OK("night"), CM_OK("full"), QUOTE_TEXT, lambda: OTHER_EVENT("ok", "fast"), V_OK, lambda: NOLOGIN("night"), lambda: REFUSED("full")])
    CASES["compare-unhealthy"] = {"kind": "custom"}   # its own block below: it is quiet while ANY line that compared came within the window, not by the newest line
    CASES["chain-shorter"] = {"kind": "custom"}   # its own block below: it compares the heads of the lines, it has no bad line and clear line
    check(sorted(alerts) == sorted(CASES), f"every rendered Alert has a case, and every case an Alert: missing={sorted(set(alerts) - set(CASES))} extra={sorted(set(CASES) - set(alerts))}")
    for name, spec in alerts.items():
        check(spec["threshold"] == 1 and spec["interval"] == "15m", f"{name}: threshold 1, interval 15m ({spec['threshold']} {spec['thresholdType']} {spec['interval']})")

    for name, c in CASES.items():
        if name not in alerts or c["kind"] == "custom":
            continue
        print(f"\n== {name} ({alerts[name]['thresholdType']}) ==")
        look = c["look"]
        if c["kind"] == "state":
            reset(heartbeat=False)
            check(not fires(name), f"{name}: no line at all, nothing at all in the table: quiet (max()/argMax of nothing)")
            reset()
            check(not fires(name), f"{name}: only another service's row: quiet")
            for pair in c["pairs"]:
                bad_fn, clear_fn = pair[0], pair[1]
                look = pair[2] if len(pair) > 2 else c["look"]   # the full run's state is looked up over verify.full.maxAgeHours, not a day
                b, ok_line = bad_fn(), clear_fn()
                reset()   # each pair starts from a clean table: the other pair's leftover lines would keep an Alert with two parts (verifier OR sealer) firing
                plant(100, b)
                check(fires(name), f"{name}: a bad line 100 s ago fires")
                plant(50, ok_line)
                check(not fires(name), f"{name}: a newer healthy line of the same job puts it back to quiet")
                plant(20, b)
                check(fires(name), f"{name}: a newer bad line fires again")
                reset()
                plant(look - 600, b)
                check(fires(name), f"{name}: a bad line just inside the look-back ({look - 600} s ago) fires")
                reset()
                plant(look + 600, b)
                check(not fires(name), f"{name}: a bad line just outside the look-back ({look + 600} s ago) is forgotten")
                reset()
                plant(300, b)
                plant(200, ok_line)
                plant(100, b)
                check(fires(name), f"{name}: bad, healthy, bad again in one window: fires (the newest decides)")
                reset()
                plant(100, b, "another-service")
                check(not fires(name), f"{name}: the same bad line from another service does not count")
                for k in c["keep"] + (list(pair[3]) if len(pair) > 3 else []):
                    reset()
                    plant(300, b)
                    plant(100, k())
                    check(fires(name), f"{name}: a newer line of another job does not clear it")
            for o in c["other"]:
                reset()
                plant(100, o())
                check(not fires(name), f"{name}: a line of another kind or job, alone, does not fire it")
        else:
            reset(heartbeat=False)
            check(fires(name), f"{name}: no line at all, an empty table: fires (an empty window is the value 0)")
            reset()
            check(fires(name), f"{name}: no line, the pipeline has other rows: fires")
            g = c["good"]()
            plant(look - 600, g)
            check(not fires(name), f"{name}: a line {look - 600} s ago (just inside {look} s): quiet")
            reset()
            plant(look + 600, g)
            check(fires(name), f"{name}: a line {look + 600} s ago (just outside): fires")
            reset()
            plant(100, g)
            check(not fires(name), f"{name}: a line 100 s ago: quiet")
            reset()
            plant(100, g, "another-service")
            check(fires(name), f"{name}: the same line from another service does not count")
            for o in c["other"]:
                reset()
                plant(100, o())
                check(fires(name), f"{name}: a line of another kind or job does not keep it quiet")
            reset()
            plant(look + 600, g)
            plant(100, g)
            check(not fires(name), f"{name}: an old line and a new one: quiet; the way back after a fire")
    # ---- the conditions of the log query
    print("\n== the conditions of the log query ==")
    PART = {"namespace": " AND ResourceAttributes['k8s.namespace.name'] = 'obs'", "scope": " AND ScopeName = ''",
            "unverified": " AND ResourceAttributes['krateo.identity.unverified'] = ''", "future": " AND Timestamp <= now() + INTERVAL 300 SECOND"}
    OWN = f"ServiceName = '{SVC}'" + "".join(PART.values())
    # one row for each condition: (seconds ago, how the row is stored)
    ROWS = {"namespace": (50, {"ns": "other"}), "scope": (50, {"scope": "request"}), "unverified": (50, {"unverified": True}), "future": (-3600, {})}
    SAY = {"namespace": "namespace", "scope": "scope", "unverified": "mark", "future": "time"}
    for name, spec in alerts.items():
        n = spec["where"].count("FROM otel_logs")
        check(n > 0 and spec["where"].count(f"FROM otel_logs WHERE {OWN}") == n, f"{name}: each of its {n} looks into the log names the service, the namespace, the scope, the mark and the time")

    hl = lambda n: job_line("krateo-audit-verifier", "ok", extra=f",'krateo.audit.verify.mode','fast','krateo.audit.checked_seals','3','krateo.audit.head_seal_seq','{n}'")  # noqa: E731
    for name, c in CASES.items():
        if name not in alerts:
            continue
        # (what, the rows before, the next line, the answer)
        if c["kind"] == "state":
            looks = [("a problem, then ok", [(600, p[0]())], p[1](), True) for p in c["pairs"]] + [("one problem", [], c["pairs"][0][0](), False)]
        elif c["kind"] == "absence":
            looks = [("silence, then ok", [], c["good"](), True)]
        elif name == "chain-shorter":
            looks = [("a shorter chain, then a high number", [(7200, hl(50)), (600, hl(3))], hl(60), True)]
        else:
            looks = [("no comparison, then one", [(UH + 600, cmp_line("ok", "fast")), (600, NOLOGIN())], cmp_line("ok", "fast"), True)]
        for what, before, line, keeps in looks:
            for part, (ago, how) in ROWS.items():
                reset()
                for a, b in before:
                    plant(a, b)
                plant(ago, line, **how)
                without = alerts[name]["where"].replace(PART[part], "")
                check(fires(name) == keeps, f"{name}: {what}: the condition on the {SAY[part]} is needed, the Alert {'fires' if keeps else 'is quiet'}")
                check(fires(name, without) != keeps, f"CONTROL {name}: without the condition on the {part} the answer is the other one")
            reset()
            for a, b in before:
                plant(a, b)
            plant(-120, line)
            check(fires(name) != keeps, f"{name}: {what}, two minutes ahead: within the condition on the time")
    # the README's query for the newest status line holds the same conditions
    m = re.search(r"    SELECT\n      JSONExtractString\(Body, 'attributes', 'krateo\.audit\.status'\).*?LIMIT 1\n", (CHART / "README.md").read_text(), re.S)
    check(bool(m) and "<namespace>" in m.group(0), "the README holds the query for the newest status line, with <namespace>")
    if m:
        reset()
        plant(600, verifier("tampered"))
        for part, (ago, how) in ROWS.items():
            plant(ago, verifier("ok"), **how)
        got = ch(m.group(0).replace("<namespace>", "obs"))
        check(got.split("\t")[0] == "tampered", f"the README's query for the newest status line holds each condition: {got[:120]}")
        got = ch("SELECT JSONExtractString(Body, 'attributes', 'krateo.audit.status') FROM otel_logs WHERE JSONExtractString(Body, 'attributes', 'service.name') = 'krateo-audit-verifier' ORDER BY Timestamp DESC LIMIT 1")
        check(got == "ok", f"CONTROL the same rows without these conditions: the other status ({got})")

    # ---- after an upgrade from 0.2.1: its hourly line has no krateo.audit.verify.mode and checked the whole chain, so it counts as BOTH modes until a newer line of each
    # exists; and the export's verify Job writes under the verifier's service name with no status at all, which must never be the line that clears or hides a state.
    print("\n== lines of 0.2.1 (no mode) and of the export's verify Job (no status) ==")
    legacy = lambda st: job_line("krateo-audit-verifier", st)  # noqa: E731
    exv = lambda: real(". /export/export-lib.sh; EVENT_SERVICE=krateo-audit-verifier EVENT_NAME=krateo.audit.export.verify emit_line INFO success '' 't' ''")  # noqa: E731
    reset()
    plant(100, legacy("tampered"))
    check(fires("chain-not-ok"), "an old tampered line (no mode) fires chain-not-ok")
    plant(50, verifier("ok", "fast"))
    check(fires("chain-not-ok"), "and a newer fast ok line does not clear it: the full state is still the old tampered line")
    plant(20, verifier("ok", "full"))
    check(not fires("chain-not-ok"), "a newer line of each mode clears it")
    reset()
    plant(100, legacy("ok"))
    check(not fires("verifier-silent"), "an old ok line (no mode) keeps verifier-silent quiet")
    check(not fires("verifier-full-pass-stale"), "and keeps verifier-full-pass-stale quiet")
    check(not fires("chain-not-ok") and not fires("chain-unreadable"), "and fires nothing else")
    reset()
    plant(300, verifier("tampered", "fast"))
    plant(100, exv())
    check(fires("chain-not-ok"), "the export verifier's line (no status) does not hide a tampered fast line")
    reset()
    plant(300, verifier("checkpoint_invalid"))
    plant(100, exv())
    check(fires("checkpoint-invalid"), "nor a checkpoint_invalid line")
    reset()
    plant(100, exv())
    check(fires("verifier-silent"), "and it does not count as a verifier line: verifier-silent still fires")

    # ---- chain-shorter: the newest verifier line's head_seal_seq (absent or not a number = 0) against the highest one of the last seven days.
    print("\n== chain-shorter ==")
    WEEK = 7 * 86400

    def hl(n, mode="fast", status="ok", service="krateo-audit-verifier"):
        return job_line(service, status, extra=f",'krateo.audit.verify.mode','{mode}','krateo.audit.checked_seals','3','krateo.audit.head_seal_seq','{n}'")

    nohead = lambda: job_line("krateo-audit-verifier", "ok", extra=",'krateo.audit.verify.mode','fast','krateo.audit.checked_seals','0','krateo.audit.verify.initializing','1'")  # noqa: E731
    reset(heartbeat=False)
    check(not fires("chain-shorter"), "chain-shorter: an empty table: quiet")
    reset()
    plant(7200, hl(10)); plant(3600, hl(11)); plant(100, hl(12))
    check(not fires("chain-shorter"), "a chain that grows: quiet")
    reset()
    plant(100, hl(12)); plant(50, hl(12))
    check(not fires("chain-shorter"), "the same head twice (nothing sealed): quiet")
    reset()
    plant(100, nohead())
    check(not fires("chain-shorter"), "a new installation (only a line without a head): quiet")
    reset()
    plant(3600, nohead()); plant(100, hl(1))
    check(not fires("chain-shorter"), "a new installation that starts to seal: quiet")
    reset()
    plant(3600, hl(50)); plant(100, nohead())
    check(fires("chain-shorter"), "all three tables dropped (the head was 50, the newest line says not initialized yet): fires")
    plant(50, hl(1))
    check(fires("chain-shorter"), "...and goes on firing while the chain is shorter than 50")
    plant(20, hl(51))
    check(not fires("chain-shorter"), "...and is quiet again when the chain passes its old head")
    reset()
    plant(7200, hl(50)); plant(100, job_line("krateo-audit-verifier", "unknown", extra=",'krateo.audit.verify.mode','full','krateo.audit.verify.complete','0','krateo.audit.verify.unknown_reason','budget','krateo.audit.checked_seals','3','krateo.audit.head_seal_seq','20'"))
    check(not fires("chain-shorter"), "a pass cut short by its budget reports the head of the part it read (20, the chain's is 50): quiet")
    plant(50, hl(30))
    check(fires("chain-shorter"), "CONTROL a finished pass whose head is lower (30 after 50): fires")
    reset()
    plant(7200, hl(50)); plant(100, hl(40))
    check(fires("chain-shorter"), "a copy restored to an earlier point (head 40 after 50): fires")
    reset()
    plant(7200, hl(50, "full")); plant(100, hl(40, "fast"))
    check(fires("chain-shorter"), "...whichever mode wrote either line (full then fast)")
    reset()
    plant(7200, hl(50, "fast")); plant(100, hl(40, "full"))
    check(fires("chain-shorter"), "...(fast then full)")
    reset()
    plant(7200, hl(10, "full")); plant(100, hl(10, "fast"))
    check(not fires("chain-shorter"), "a full line and a fast line with the same head: quiet")
    reset()
    plant(WEEK - 600, hl(50)); plant(100, hl(3))
    check(fires("chain-shorter"), "the higher head is just inside the seven days: fires")
    reset()
    plant(WEEK + 600, hl(50)); plant(100, hl(3))
    check(not fires("chain-shorter"), "the higher head is just outside the seven days: forgotten, quiet")
    reset()
    plant(3600, hl(50)); plant(100, job_line("krateo-audit-verifier", "unreadable", extra=",'krateo.audit.verify.mode','full'"))
    check(not fires("chain-shorter"), "a newest line that says unreadable (no head) is not a shorter chain: quiet")
    reset()
    plant(3600, hl(50)); plant(100, local_line("krateo-audit-verifier", "unreadable"))
    check(not fires("chain-shorter"), "...also the one written without the database: quiet")
    reset()
    plant(3600, hl(50)); plant(100, local_line("krateo-audit-verifier", "store_unreachable"))
    check(not fires("chain-shorter"), "the database away at minute 7 (store_unreachable, no verdict): quiet")
    plant(50, nohead())
    check(fires("chain-shorter"), "...and a 'not initialized yet' line after it: fires")
    reset()
    plant(300, local_line("krateo-audit-verifier", "store_unreachable")); plant(100, local_line("krateo-audit-verifier", "store_unreachable"))
    check(not fires("chain-shorter"), "only store_unreachable lines: quiet")
    reset()
    plant(3600, hl(50)); plant(100, hl("abc"))
    check(fires("chain-shorter"), "a head that is not a number counts as 0 and never raises an error: fires")
    reset()
    plant(7200, hl("abc")); plant(100, hl(3))
    check(not fires("chain-shorter"), "...an old line that is not a number does not raise either: quiet")
    reset()
    plant(3600, hl(50, service="krateo-audit-sealer")); plant(100, hl(3))
    check(not fires("chain-shorter"), "only the verifier's lines count: a sealer line with a high number does not")
    reset()
    plant(3600, hl(50)); plant(100, hl(3), "another-service")
    check(not fires("chain-shorter"), "...and another service's lines do not count either: quiet")
    reset()
    plant(3600, hl(50)); plant(100, exv())
    check(not fires("chain-shorter"), "the export verifier's line (no status, no head) is not the newest line: quiet")

    # ---- compare-silent: a line of the FAST run, of any status, is a sign of life; the night run's is not
    print("\n== compare-silent: which lines are a sign of life ==")
    SL = int(CMP["silentAfterSeconds"])
    for what, fn, quiet in (("no login, fast run", lambda: NOLOGIN("fast"), True), ("a refused login, fast run", lambda: REFUSED("fast"), True), ("no login, night run", lambda: NOLOGIN("night"), False),
                            ("a mismatch of the fast run", lambda: cmp_line("compare_mismatch", "fast"), True), ("a mismatch of the full run", lambda: cmp_line("compare_mismatch", "full"), False)):
        reset()
        plant(100, fn())
        check(fires("compare-silent") != quiet, f"compare-silent: the line of {what}, 100 s ago: {'quiet (a sign of life)' if quiet else 'not a sign of life, fires'}")
        reset()
        plant(SL + 600, fn())
        check(fires("compare-silent"), f"compare-silent: the same line {SL + 600} s ago, outside the window: fires")

    # ---- compare-unhealthy: a compare_not_permitted / compare_timeout / compare_unreadable line within unhealthyAfterSeconds, no line that compared within it, AND the oldest line of the
    # compare within the look-back at least unhealthyAfterSeconds old ("bad for a day"; the first hours of a new installation open nothing).
    print("\n== compare-unhealthy ==")
    LB = int(CMP["unhealthyLookbackSeconds"])
    HIST = lambda: plant(UH + 600, cmp_line("ok", "fast"))   # a compare that worked, a little more than a window ago: the compare has been running for longer than the window  # noqa: E731
    BADS = (("no login", lambda: NOLOGIN()), ("a refused login", lambda: REFUSED()), ("a night run without a login", lambda: NOLOGIN("night")), ("a timeout", lambda: cmp_line("compare_timeout")),
            ("an unreadable table", lambda: cmp_line("compare_unreadable", "full")), ("not permitted", lambda: cmp_line("compare_not_permitted")))
    GOODS = (("ok", "ok"), ("a mismatch", "compare_mismatch"), ("duplicates", "compare_duplicates"), ("nothing to compare", "compare_nothing_to_compare"))
    check(LB >= 2 * UH, f"the look-back ({LB} s) is at least twice the window ({UH} s)")
    reset(heartbeat=False)
    check(not fires("compare-unhealthy"), "compare-unhealthy: nothing at all in the table: quiet")
    reset()
    check(not fires("compare-unhealthy"), "compare-unhealthy: only another service's row: quiet")
    for what, fn in BADS:
        reset()
        HIST()
        plant(100, fn())
        check(fires("compare-unhealthy"), f"compare-unhealthy: {what}, 100 s ago, nothing that compared in the window, the compare running longer than the window: fires")
        reset()
        HIST()
        plant(UH - 600, fn())
        check(fires("compare-unhealthy"), f"compare-unhealthy: {what}, just inside the window: fires")
        reset()
        HIST()
        plant(UH + 600, fn())
        check(not fires("compare-unhealthy"), f"compare-unhealthy: {what}, just outside the window: quiet")
        reset()
        HIST()
        plant(100, fn(), "another-service")
        check(not fires("compare-unhealthy"), f"compare-unhealthy: {what} from another service: quiet")
        reset()
        plant(100, fn())
        check(not fires("compare-unhealthy"), f"compare-unhealthy: {what} as the first line there is, 100 s ago (a new installation): quiet")
    # the first line of the compare, a bad one: bad for a day only once that line is a day old
    for ago, want in ((3600, False), (UH - 600, False), (UH + 600, True), (3 * DAY, True), (6 * DAY, True)):
        reset()
        plant(ago, NOLOGIN())
        plant(100, NOLOGIN())
        check(fires("compare-unhealthy") == want, f"compare-unhealthy: the first line (no login) {ago} s ago, and another 100 s ago: {'fires' if want else 'quiet'}")
    for gname, gstatus in GOODS:
        reset()
        HIST()
        plant(100, NOLOGIN())
        plant(50, cmp_line(gstatus, "night"))
        check(not fires("compare-unhealthy"), f"compare-unhealthy: a line that compared ({gname}, night run) 50 s ago puts it back to quiet")
    reset()
    HIST()
    plant(100, NOLOGIN())
    plant(50, cmp_line("ok", "fast"))
    plant(20, NOLOGIN())
    check(not fires("compare-unhealthy"), "compare-unhealthy: a login that goes missing again after an ok line stays quiet until that line is a day old")
    reset()
    plant(UH - 600, cmp_line("ok", "fast"))
    plant(100, NOLOGIN())
    check(not fires("compare-unhealthy"), "compare-unhealthy: the last ok line is a day less ten minutes old: quiet")
    # a compared line long ago and since then only refusals: fires, on day 3 and on day 6 of it, and on day 8 (a line older than the look-back is not needed: the refusals themselves are old enough)
    for days in (3, 6, 8):
        reset()
        plant(days * DAY, cmp_line("ok", "fast"))
        for k in range(days * 2 - 1, -1, -1):
            plant(k * 43200 + 100, REFUSED())
        check(fires("compare-unhealthy"), f"compare-unhealthy: the last ok line {days} days ago and only refusals every 12 hours since: fires")
    reset()
    for k in range(8 * 2, -1, -1):
        plant(k * 43200 + 100, NOLOGIN())
    check(fires("compare-unhealthy"), "compare-unhealthy: a log of only refusals every 12 hours for 8 days (older than the look-back): fires")
    # the edge: one line is the oldest within the look-back; a first line just inside the look-back and nothing between, and the same just outside
    reset()
    plant(LB - 600, NOLOGIN())
    plant(100, NOLOGIN())
    check(fires("compare-unhealthy"), "compare-unhealthy: the oldest line just inside the look-back: fires")
    reset()
    plant(LB + 600, NOLOGIN())
    plant(100, NOLOGIN())
    check(not fires("compare-unhealthy"), "compare-unhealthy: the only older line is outside the look-back (the log has nothing between): quiet. This is the edge: the compare's lines must reach back a window within the look-back")
    # a run that stops entirely is compare-silent's: no line at all, however old the history, does not fire this one
    reset()
    HIST()
    check(not fires("compare-unhealthy") and fires("compare-silent"), "compare-unhealthy: the compare stopped (only an old ok line): quiet here, and compare-silent fires")
    for what, fn in (("a plain text row that quotes the status", lambda: "the status compare_not_permitted of krateo.audit.compare, only quoted"),
                     ("a verifier line with the status", lambda: OTHER_EVENT("compare_not_permitted")), ("a verifier line with the status unreadable", lambda: OTHER_EVENT("compare_unreadable"))):
        reset()
        HIST()
        plant(100, fn())
        check(not fires("compare-unhealthy"), f"compare-unhealthy: {what} does not count as the compare's line: quiet")
    reset()
    plant(2 * DAY, "the status ok of krateo.audit.compare, only quoted in a plain text row, long ago")
    plant(2 * DAY, OTHER_EVENT("ok"))
    plant(100, NOLOGIN())
    check(not fires("compare-unhealthy"), "compare-unhealthy: quoted old lines (text, another event) are not the compare's first line: still quiet (a new installation)")
    reset()
    HIST()
    plant(100, NOLOGIN())
    plant(50, "the status ok of krateo.audit.compare, only quoted in a plain text row")
    plant(40, OTHER_EVENT("ok"))
    check(fires("compare-unhealthy"), "compare-unhealthy: a quoted ok line, in text or from another event, is not a compare: still fires")
finally:
    dk("rm", "-f", NAME, check_rc=False)

print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED'}")
sys.exit(1 if FAILS else 0)
