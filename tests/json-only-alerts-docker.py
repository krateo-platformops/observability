#!/usr/bin/env python3
"""A row stored without its text still opens the alerts its line would have opened (otel-collector-daemonset 0.1.73, krateo-observability).

In a container of config.jsonOnlyContainers a line that is not JSON is stored without its text; the row names the phrases of a fixed list that the line contains.
The five alerts that look for a phrase in any program's text must count such a row as they would count the line. For an assistant (a container named kagent) the phrases of a
crash count in sre-assistant-crashed instead of sre-app-panic and sre-app-out-of-memory (krateo-observability 0.1.138). Both charts are rendered; nothing is copied here:
  1. every phrase and pattern the five conditions look for in Body has its entry in the collector's list, with the same rule on upper and lower case, and the list has
     no other. What has another form there stands in the tables below with its exact text, so a changed, new or removed one is a finding too;
     And EVERY alert that this repository's charts render, with all that adds one switched on, is looked through: one that searches the whole text of a line and is
     not of the five needs an entry in OTHERS, with what it searches for and why it needs no phrase in the list. So a new one is a finding until somebody decides;
  2. lines through the rendered pipeline in the pinned collector image, then the stored rows AND the lines themselves in ClickHouse: each of the five rendered
     conditions counts a row exactly when it counts the line, with the mark and the path on it, from a container of another name. From the container kagent the first two count
     none, sre-assistant-crashed fires for exactly the rows they would have counted, and the other three count the same as before. Every phrase, in the other case too, every pair of two phrases, near misses, and lines without any;
  3. crash reports of three languages with a planted text: sre-assistant-crashed fires for the container kagent and for no other, where the alert of its kind counts them; the planted text is nowhere in what the collector wrote;
  4. CONTROLS: a phrase changed in an alert, one taken out of the list and one without its last space are findings of 1, and so are a sixth alert, in five forms,
     and an alert of OTHERS that searches for something else; without the statements that name the
     phrases the crash reports are not counted.
Run: python3 tests/json-only-alerts-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import datetime as dt
import importlib.util
import itertools
import json
import pathlib
import re
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hack"))
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import chart_schema  # noqa: E402
import platform_parts  # noqa: E402  (an alert per part of the platform)


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


own = module("owntext", "alerts-own-text-docker.py")  # every chart that renders alerts, with all that adds one switched on
so = module("scripts", "script-output-docker.py")  # the log files and the pipeline
da = module("defalerts", "definition-alerts-docker.py")  # the rendered alerts and ClickHouse
gw = so.gw

PANIC, OOM, TIMEOUTS, RBAC, CERT = RULES = ("sre-app-panic", "sre-app-out-of-memory", "sre-upstream-timeouts", "sre-rbac-denied-burst", "sre-certificate-expiry-warning")
ASSISTANT = "sre-assistant-crashed"  # asks whether such a row of a container named kagent is there: it matches every row of the store or none
GONE = "text not stored, not a JSON line"
P = "PLANTED"
# Patterns of the alerts, by their exact text -> the phrases of the list that stand for them.
PATTERNS = {
    '(["]|[:;] )(deadline exceeded|network timeout|DNS lookup failed)': ["deadline exceeded", "network timeout", "DNS lookup failed"],
    "was refused([:] Forbidden)? [(]403[)]": ["was refused (403)"],
    '([:;] |")(TLS certificate (signed|does not|is not|verification)|the peer does not speak TLS)':
        ["TLS certificate signed", "TLS certificate does not", "TLS certificate is not", "TLS certificate verification", "the peer does not speak TLS"],
}
# Two words that must both be in the line -> one phrase that holds both.
BOTH = {("certificate", "expir"): "certificate expir"}
# Looked for in Body as well, but not a phrase to name: the exact text and why.
NOT_NAMED = {
    "has expired": "the condition next to it, `expir`, already holds",
    "dynamic_source.go": "part of a NOT: a line of the API server's own", '"Certificate needs renewal"': "part of a NOT: the same line",
    "netlink_metrics.go": "part of a NOT: a line of netd", "pods are:": "part of a NOT: the same line",
}
# Patterns for a field of a JSON text; a line that is not JSON has none. The same pattern over the whole line is a finding.
JSON_ONLY = {"(^|[:;] )403 Forbidden($|[,;])"}
# Every other alert that searches the whole text of a line: what it searches for, and why the collector's list needs no phrase for it.
OTHERS = {
    ASSISTANT: ({"tokens: text not stored json", '^text not stored, not a JSON line; it contains ("[^"]+", )*"(panic: |Traceback [(]most recent call last[)]|Unhandled exception|out of memory|OutOfMemoryError|cannot allocate memory)"'},
                "the text such a row begins with and the phrases of sre-app-panic and sre-app-out-of-memory, which are in the list; parts 2 and 3 run it over the rows as they are stored"),
    "sre-krateo-composition-reconcile-error": ({"Reconciler error", "context canceled", "the object has been modified", "(^|[:;] )canceled($|;)", "409 Conflict", "was refused([:] Conflict)? [(]409[)]"},
                                               "a line of the composition controllers, whose containers are not in jsonOnlyContainers"),
    "sre-jwt-in-telemetry": ({"eyJ[A-Za-z0-9._-]{20,}"}, "looks for a token in what is stored; of a row without its text nothing is stored"),
    "sre-audit-queue-not-sent": ({"tokens: audit queue records could not sent before shutdown", "^[0-9/]+ [0-9:.]+ WARN audit queue: records could not be sent before shutdown( |$)",
                                  '^time=[^ ]+ level=WARN msg="audit queue: records could not be sent before shutdown"( |$)'},
                                 "a line of the programs that write audit records, whose containers are not in jsonOnlyContainers"),
    "sre-audit-export-failing": ({"tokens: audit records otlp endpoint", "tokens: otlp export", "tokens: audit records dropped queue full", "tokens: otel export sdk error v1 logs",
                                  "tokens: v1 logs", "tokens: able request failure body", "tokens: otlp partial success",
                                  '^[0-9/]+ [0-9:]+ (((processor export timeout|context deadline exceeded|context canceled|max retry time elapsed|max retry time would elapse): retry-able request failure: )?'
                                  'Post "https?://[^" ]+/v1/logs": |(processor export timeout|context deadline exceeded|context canceled|max retry time elapsed|max retry time would elapse): '
                                  'retry-able request failure: body: |failed to send logs to https?://[^ ]+/v1/logs: |OTLP partial success: .*[(][1-9][0-9]* logs rejected[)])'},
                                 "the first four are only a filter, a field of the JSON line is compared too; the others are for a plain line of a rest-dynamic-controller, whose container is not in jsonOnlyContainers"),
    "sre-audit-retention-too-short": ({"tokens: schema warn expiry", "^schema: WARN table (?:default[.]krateo_audit|krateo_security[.]krateo_security_logs): expiry (?:too short|not as expected): "},
                                      "a line of the schema Job, whose container is not in jsonOnlyContainers"),
    "sre-export-records-not-delivered": ({"tokens: corrupted database file renamed", r"^[0-9]{4}-[0-9:.TZ+-]+\\s+\\w+\\s+(\\S+\\s+)?Corrupted database file renamed"},
                                         "a line of the export collector, whose container is not in jsonOnlyContainers"),
    "sre-kyverno-requests-dropped": ({"tokens: number updaterequests exceeds threshold", "the number of updaterequests exceeds the threshold"},
                                     "a line of Kyverno's controllers, whose containers are not in jsonOnlyContainers"),
    "sre-control-plane-rollback-repeated": ({"tokens: rolling back release", "rolling back release"},
                                            "a line of a virtual cluster's control plane, whose container is not in jsonOnlyContainers"),
}
CONTAINERS = ["kagent"]  # the default of jsonOnlyContainers; the reasons above hold for this list
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


# ------------------------------------------------------------------------------------------------------------------ the two lists --
def looked_for(where):
    """-> ({(text, any case)}, {pattern}) of one alert's condition"""
    unquote = lambda s: s.replace("\\'", "'").replace("''", "'")
    text = r"'((?:[^'\\]|\\.|'')*)'"
    plain = {(unquote(m[1]), m[0] != "") for m in re.findall(r"\bposition(CaseInsensitive)?\(Body, " + text + r"\)", where)}
    # e: a field of the JSON line, also with some words taken out of it first
    return plain, {unquote(x[-1]) for x in re.findall(r"\bmatch\((?:Body|e|replaceAll\(e, " + text + ", " + text + r"\)), " + text + r"\)", where)}


def named(statements):
    """-> {phrase: (any case, its position)} of the collector's rendered statements"""
    out = {}
    for s in statements:
        m = re.match(r'set\(cache\["found"\], Concat\(\[cache\["found"\], ", \\"(.*)\\""\], ""\)\) where (.*)$', s)
        if m:
            out[m[1]] = ("(?i)" in m[2], len(out))
    return out


FIELD = r"JSONExtract(?:String|Int|Bool)\(Body, '[^']+'(?:, '[^']+')*\)"
# A search for words right before a condition that compares a field of the JSON line with a text: a filter, the row must be JSON all the same.
FILTER = re.compile(r"hasAllTokens\(lower\(Body\), \[[^\]]*\]\)\)? AND (?=(?:%s != '[^']*' AND )*(?:%s (?:= '[^']|IN \('[^'])|match\(%s, '))" % (FIELD, FIELD, FIELD))


def searched(sql):
    """What a condition searches for in the whole text of a line. A use of Body that is not understood is returned as it stands, so it can be in no table."""
    rest = re.sub(r"\b(?:isValidJSON\(Body\)|JSON\w+\(Body, )", "", FILTER.sub("", sql))
    out = {"tokens: " + " ".join(re.findall(r"'([^']*)'", x)) for x in re.findall(r"\bhasAllTokens\(lower\(Body\), \[([^\]]*)\]\)", rest)}
    rest = re.sub(r"\bhasAllTokens\(lower\(Body\), \[[^\]]*\]\)", "", rest)
    literal = r"\b(?:Body|(?<=, )Body\)), '((?:[^'\\]|\\.|'')*)'"
    out |= {x.replace("\\'", "'").replace("''", "'") for x in re.findall(literal, rest)}
    rest = re.sub(literal, "", rest)
    return out | {"not understood: " + rest[max(0, m.start() - 60):m.start() + 60] for m in re.finditer(r"\bBody\b", rest)}


def conditions(spec):
    """Every SQL text of a rendered alert, whatever its field is called; the texts for people are not conditions."""
    if isinstance(spec, dict):
        return [x for k, v in spec.items() if k not in ("displayName", "description", "runbook") for x in conditions(v)]
    if isinstance(spec, list):
        return [x for v in spec for x in conditions(v)]
    return [spec] if isinstance(spec, str) else []


def nobody_decided(every):
    """Alerts that search the whole text of a line and are neither of the five nor in OTHERS as they stand; entries of OTHERS that are no longer true."""
    bad = []
    for name, spec in every.items():
        got = set().union(*[searched(x) for x in conditions(spec)] or [set()])
        want = OTHERS.get(name, (set(), ""))[0]
        if name not in RULES and got != want:
            bad.append(f"{name} searches the text of a line for {sorted(got)}, the table says {sorted(want)}")
    return bad + [f"an entry of OTHERS is no alert: {x}" for x in OTHERS if x not in every]


def every_alert(root):
    """-> ({name: spec} of all charts, the names of the values that did not render)"""
    values = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())["defaultAlerts"]
    values["alerts"] = [a for a in values["alerts"] if a.get("gate") != "securityLogReads"]   # the two alerts of the record of reads render only with global.securityLogReads and the roles it needs: tests/security-log-reads-docker.py has them; they read no text of a line
    on = [y for g in values["gates"] for y in ("--set", f"defaultAlerts.gates.{g}=true")]
    out = da.render(root, "--set", "defaultAlerts.extended=true", "--set", "defaultAlerts.sessionRelay.enabled=true", *on)
    # an alert that stands in where container logs are not collected renders only there
    stand_in = {a["name"] for a in values["alerts"] if a.get("gate") == "withoutContainerLogs"}
    both = sorted(stand_in & set(out))
    out.update({n: a for n, a in da.render(root, "--set", "defaultAlerts.extended=true", "--set", "defaultAlerts.sessionRelay.enabled=true", *on, "--set", "defaultAlerts.containerLogs=false").items() if n in stand_in})
    missing = sorted({a["name"] for a in platform_parts.expand(values)} - set(out)) + [f"{n} stands in for container logs and renders with them" for n in both]
    for chart, (args, _) in own.OTHERS.items():
        got = own.render_other(root, chart, args)
        if not got or set(got) & set(out):
            missing.append(f"{chart}: {len(got)} alerts, names there twice: {sorted(set(got) & set(out))}")
        out.update(got)
    charts = {str(p.relative_to(root).parent.parent) for p in root.glob("charts/*/templates/*.yaml") if re.search(r"^kind: Alert$", p.read_text(), re.M)}
    return out, missing + [f"{c} renders alerts and is not looked through" for c in sorted(charts - {"charts/krateo-observability", *own.OTHERS})]


def findings(wheres, phrases):
    """What is in one of the two lists and not in the other."""
    want, bad, seen = {}, [], set()
    for rule, where in wheres.items():
        plain, patterns = looked_for(where)
        words = {t for t, _ in plain}
        # every use of Body must be one this test reads: another function would be a phrase nobody looks at
        rest = re.sub(r"\b(?:position|positionCaseInsensitive|match|JSONHas|JSONType|JSONExtract(?:String|Int|Raw|Bool))\(Body, ", "", where)
        if re.search(r"\bBody\b", rest):
            bad.append(f"{rule}: Body is read in a way this test does not know: {rest[max(0, re.search(r'.Body.', rest).start() - 60):][:120]}")
        for pair, phrase in BOTH.items():
            if set(pair) <= words:
                want[phrase] = True
                plain -= {(x, True) for x in pair}
                seen |= {pair}
        for text, any_case in plain:
            if text in NOT_NAMED:
                seen.add(text)
            else:
                if want.setdefault(text, any_case) != any_case:
                    bad.append(f"{rule}: {text!r} with another rule on upper and lower case than in an alert before it")
        for p in patterns:
            seen.add(p)
            if p in PATTERNS:
                want.update({x: False for x in PATTERNS[p]})
            elif p not in JSON_ONLY:
                bad.append(f"{rule}: a pattern nobody mapped: {p}")
            elif f"match(Body, '{p}')" in where:
                bad.append(f"{rule}: a pattern for a field of the JSON line is looked for in the whole line: {p}")
    bad += [f"an entry of this test's tables is in no alert: {x!r}" for x in [*PATTERNS, *BOTH, *NOT_NAMED, *JSON_ONLY] if x not in seen]
    bad += [f"an alert looks for {x!r}, the collector's list has no such phrase" for x in want if x not in phrases]
    bad += [f"the collector's list has {x!r}, no alert looks for it" for x in phrases if x not in want]
    bad += [f"{x!r}: upper and lower case matter in only one of the two" for x in want if x in phrases and want[x] != phrases[x][0]]
    return bad


# ------------------------------------------------------------------------------------------------------------------------ the lines --
NEEDS_PREFIX = {x for p, xs in PATTERNS.items() if p.startswith("(") for x in xs}


def in_line(phrase, lead=": "):
    if phrase == BOTH[("certificate", "expir")]:
        return "the CERTIFICATE of made-up-host will soon Expire"
    return (lead if phrase in NEEDS_PREFIX else " ") + phrase.lstrip() + " "


def lines(phrases):
    """[(what, line)]: one row each."""
    out = [(f"phrase {x!r}", f"{P} made up{in_line(x)}{P}") for x in phrases]
    out += [(f"phrase {x!r} in capitals", f"{P} made up{in_line(x).upper()}{P}") for x in phrases]
    out += [(f"phrase {x!r} after {lead!r}", f"{P} made up{in_line(x, lead)}{P}") for x in sorted(NEEDS_PREFIX) for lead in ("; ", '"', " ", "-", ":")]
    out += [(f"both {a!r} and {b!r}", f"{P}{in_line(a)}{P}{in_line(b)}{P}") for a, b in itertools.combinations(phrases, 2)]
    out += [(f"near miss {x!r}", f"{P} {x} {P}") for x in (
        "panic:at once", "panicked", "Traceback", "unhandled exception", "out of  memory", "outofmemoryerror", "context deadline", "403 Forbidden", "failed:403 Forbidden",
        "a step: 403 Forbidden, secrets", "was refused: Conflict (403)", "was refused (404)", "was refused 403", "a certificate", "it will expire", "x509:certificate", "a TLS certificate", "accessdenied")]
    out += [("other form", f"{P} x was refused: Forbidden (403) {P}"), ("the phrase first", f"panic: {P}"), ("the phrase last", f"{P} permission denied"),
            ("no phrase", f"{P} a plain line"), ("a JSON text that is not the runtime's", f'{{"msg":"{P} permission denied"}}')]
    return out


CRASHES = {
    "go": (PANIC, [f"panic: runtime error: {P}-go", "", "goroutine 1 [running]:", f"main.main() {P}-go", f"\t/src/main.go:1 +0x1 {P}-go"]),
    "go, memory": (OOM, [f"fatal error: runtime: out of memory {P}-gomem", "", "runtime stack:", f"runtime.throw({P}-gomem)"]),
    "python": (PANIC, ["Traceback (most recent call last):", f'  File "/app/{P}-py.py", line 1, in <module>', f"ValueError: {P}-py"]),
    "java": (OOM, [f'Exception in thread "{P}-java" java.lang.OutOfMemoryError: Java heap space', f"\tat made.up.Main.main(Main.java:1) {P}-java"]),
}


def through(image, relay, transform, files):
    """One file per entry of `files`. -> ([the stored rows of each file], everything written, the log)"""
    c = gw.Collector(image, so.agent_config(relay, transform))
    try:
        gw.time.sleep(3)  # a file that appears after the start is read from its beginning
        where = [so.folder("agents", f"made-up-{i}", "kagent", 700 + i) for i in range(len(files))]
        for i, text in enumerate(files):
            d = c.work / "pods" / where[i]
            d.mkdir(parents=True)
            (c.work / "new.log").write_text("".join(gw.cri("stderr", x, i + 1) for x in text))
            (c.work / "new.log").rename(d / "0.log")  # the whole file appears at once
        last, quiet, end = -1, gw.time.monotonic(), gw.time.monotonic() + 180
        while gw.time.monotonic() - quiet < 15 and gw.time.monotonic() < end:  # the receiver holds the last entry of a file for 5 seconds
            got = len(gw.records(c.work / "out" / "files.jsonl"))
            if got != last:
                last, quiet = got, gw.time.monotonic()
            gw.time.sleep(1)
        by = {}
        for _, lr in gw.records(c.work / "out" / "files.jsonl"):
            by.setdefault(lr["attributes"].get("log.file.path"), []).append(lr["body"].get("stringValue", ""))
        return [by.get(f"/var/log/pods/{w}/0.log", []) for w in where], "".join(x.read_text() for x in sorted((c.work / "out").glob("*.jsonl"))), c.log()
    finally:
        c.close()


def counted(db, wheres, bodies, container=None):
    """-> {alert: {the numbers of the bodies it counts}}. container: the rows as the collector stores a line that is not JSON, from a container of that name; without it, plain lines."""
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    loaded = [da.log_row(now, b, f"made-up-{i}") for i, b in enumerate(bodies)]
    for i, r in enumerate(loaded if container else []):
        r["ResourceAttributes"].update({"k8s.container.name": container, "k8s.pod.name": f"made-up-{i}"})
        r["LogAttributes"] = {"log.iostream": "stderr", "log.file.path": f"/var/log/pods/agents_made-up-{i}_1/{container}/0.log", so.MARK: "not a JSON line"}
    db.load(loaded)
    stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
    if stored != len(bodies):
        raise SystemExit(f"FAIL {len(bodies)} rows were sent and {stored} are stored")
    return {r: {int(x.rsplit("-", 1)[1]) for x in da.ch(db.port, f"SELECT ServiceName FROM otel_logs WHERE ({w}) FORMAT TSV").split()} for r, w in wheres.items()}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    alerts = da.render(root, "--set", "defaultAlerts.extended=true")
    wheres = {r: alerts[r]["where"] for r in RULES}
    relay, image = gw.daemonset(root)
    tr = relay["processors"]["transform"]
    block = [b for b in tr["log_statements"] if any("cache[\"found\"]" in s for s in b["statements"])]
    check(len(block) == 1, f"one group names the phrases ({len(block)})")
    phrases = named(block[0]["statements"])

    print("--- 1. the two lists")
    bad = findings(wheres, phrases)
    check(len(phrases) >= 20 and not bad, f"1. the {len(phrases)} phrases of the collector are what the five alerts look for ({bad})")

    every, missing = every_alert(root)
    check(len(every) >= 70 and not missing, f"1. {len(every)} alerts are looked through, all that the charts have ({missing})")
    bad = nobody_decided(every)
    check(not bad, f"1. an alert that searches the whole text of a line is one of the five or has its entry ({bad})")

    names = yaml.safe_load((root / "charts/otel-collector-daemonset/values.yaml").read_text())["opentelemetry-collector"]["config"]["jsonOnlyContainers"]
    check(names == CONTAINERS, f"1. the containers whose lines are stored without their text are the ones the reasons of OTHERS are written for ({names})")

    print("--- 2. rows and lines")
    cases = lines(list(phrases))
    texts = [x for _, x in cases]
    # a line that begins with two spaces or } would be joined to the one before: none does, so there is a row for each line
    files = [texts] + [x for _, x in CRASHES.values()]
    rows, raw, log = through(image, relay, tr, files)
    check(not so.errors(log), f"no statement failed ({so.errors(log)[:2]})")
    check(len(rows[0]) == len(texts), f"2. one row for each of the {len(texts)} lines ({len(rows[0])})")
    check(P not in raw, "2/3. nothing of a line is in what the collector wrote, only phrases of the list")
    form = re.compile(re.escape(GONE) + r'(?:; it contains "(?:' + "|".join(map(re.escape, phrases)) + r')"(?:, "(?:' + "|".join(map(re.escape, phrases)) + r')")*)?$')
    check(rows[0] and all(form.match(b) for f in rows for b in f), f"2. every row is the fixed text and phrases of the list ({[b for f in rows for b in f if not form.match(b)][:2]})")
    order = [[phrases[x][1] for x in re.findall(r'"([^"]*)"', b)] for b in rows[0]]
    check(all(o == sorted(o) for o in order) and max(map(len, order), default=0) >= 2, "2. several phrases stand in the order of the list")
    plain = [b for (what, _), b in zip(cases, rows[0]) if what == "no phrase"]
    check(plain == [GONE], f"2. a line without a phrase ({plain})")
    with da.DB(root) as db:
        step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r", non_replicated_deduplication_window = [0-9]+", "", step).rstrip().rstrip(";"))  # the same rows are loaded again and must be stored again
        fires = lambda bodies, container: bool(counted(db, {ASSISTANT: alerts[ASSISTANT]["where"]}, bodies, container)[ASSISTANT])
        lines_, rows_, theirs = counted(db, wheres, texts), counted(db, wheres, rows[0], "web"), counted(db, wheres, rows[0], "kagent")
        for r in RULES:
            differ = [(cases[i][0], rows[0][i]) for i in sorted(lines_[r] ^ rows_[r]) if i < len(rows[0])]
            check(not differ and lines_[r] and len(lines_[r]) < len(texts), f"2. {r} counts {len(rows_[r])} rows and {len(lines_[r])} lines, the same ones ({differ[:3]})")
        check(not any(i in rows_[r] for r in RULES for i, b in enumerate(rows[0]) if b == GONE), "2. a row that names no phrase is counted by none of the five")

        check(not theirs[PANIC] and not theirs[OOM], f"2. from the container kagent {PANIC} and {OOM} count no row ({sorted(theirs[PANIC] | theirs[OOM])[:3]})")
        check(all(theirs[r] == rows_[r] for r in (TIMEOUTS, RBAC, CERT)), "2. and the other three count the same rows")
        crashed = rows_[PANIC] | rows_[OOM]
        rest = [b for i, b in enumerate(rows[0]) if i not in crashed]
        check(rest and not fires(rest, "kagent"), f"2. {ASSISTANT} is silent over the {len(rest)} rows without a phrase of a crash")
        alone = [i for i in sorted(crashed) if cases[i][0].startswith("phrase ")]
        silent = [cases[i][0] for i in alone if not fires([rows[0][i]], "kagent")]
        check(len(alone) >= 6 and not silent, f"2. it fires for each of the {len(alone)} rows with one phrase of a crash ({silent})")
        check(not fires(rows[0], "web"), "2. and for no row of a container of another name")

        print("--- 3. crash reports")
        crash = {name: rows[1 + i] for i, name in enumerate(CRASHES)}
        for name, (rule, _) in CRASHES.items():
            check(fires(crash[name] or ["none"], "kagent") and not any(counted(db, wheres, crash[name] or ["none"], "kagent")[r] for r in (PANIC, OOM)), f"3. {name}: from the container kagent only {ASSISTANT} fires")
            got = counted(db, wheres, crash[name] or ["none"], "web")
            check(len(got[rule]) >= alerts[rule]["threshold"], f"3. {name}: {rule} counts it ({len(got[rule])} of {len(crash[name])} rows: {crash[name][:1]})")

        print("--- 4. controls")
        bare = copy.deepcopy(tr)
        for b in bare["log_statements"]:
            b["statements"] = [s for s in b["statements"] if not s.startswith('set(cache["found"], Concat(')]
        rows2, _, _ = through(image, relay, bare, [x for _, x in CRASHES.values()])
        for (name, (rule, _)), got in zip(CRASHES.items(), rows2):
            check(got and not counted(db, wheres, got, "web")[rule] and not fires(got, "kagent"), f"4. CONTROL {name}: without the statements that name the phrases {rule} and {ASSISTANT} count nothing ({got[:1]})")
        space = [b.replace('"panic: "', '"panic:"') for b in crash["go"]]
        check(space != crash["go"] and not counted(db, wheres, space, "web")[PANIC] and not fires(space, "kagent"), "4. CONTROL: `panic: ` without its last space is not counted")
    changed = {**wheres, PANIC: wheres[PANIC].replace("Unhandled exception", "Uncaught exception")}
    check(changed != wheres and len(findings(changed, phrases)) == 2, f"4. CONTROL: a phrase changed in an alert ({findings(changed, phrases)})")
    fewer = {k: v for k, v in phrases.items() if k != "AccessDenied"}
    check(len(findings(wheres, fewer)) == 1, f"4. CONTROL: a phrase taken out of the list ({findings(wheres, fewer)})")
    spaceless = {("panic:" if k == "panic: " else k): v for k, v in phrases.items()}
    check(len(findings(wheres, spaceless)) == 2, f"4. CONTROL: a phrase without its last space ({findings(wheres, spaceless)})")
    whole = {**wheres, RBAC: wheres[RBAC] + f" OR match(Body, '{min(JSON_ONLY)}')"}
    check(len(findings(whole, phrases)) == 1, f"4. CONTROL: a pattern for a field of the JSON line, looked for in the whole line ({findings(whole, phrases)})")
    twice = {**wheres, OOM: wheres[OOM] + " OR position(Body, 'connection refused') > 0"}
    check([x for x in findings(twice, phrases) if "than in an alert before it" in x], f"4. CONTROL: a phrase in two alerts, with and without upper and lower case ({findings(twice, phrases)})")
    for form in ("position(Body, 'made-up phrase') > 0", "startsWith(Body, 'made-up phrase')", "Body LIKE '%made-up phrase%'", "hasAllTokens(lower(Body), ['made', 'up'])",
                 "hasAllTokens(lower(Body), ['made', 'up']) AND JSONExtractString(Body, 'msg') = ''"):
        got = nobody_decided({**every, "made-up-sixth": {"where": "ServiceName != '' AND " + form}})
        check(len(got) == 1 and "made-up-sixth" in got[0], f"4. CONTROL: a sixth alert with {form} is a finding ({got})")
    fine = "hasAllTokens(lower(Body), ['made', 'up']) AND JSONExtractString(Body, 'msg') = 'made up'"
    check(not nobody_decided({**every, "made-up-sixth": {"where": fine}}), "4. a sixth alert that compares a field of the JSON line is none")
    name = "sre-jwt-in-telemetry"
    got = nobody_decided({**every, name: json.loads(json.dumps(every[name]).replace("eyJ[", "eyK["))})
    check(len(got) == 1 and name in got[0], f"4. CONTROL: an alert of OTHERS that searches for something else ({got})")
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
