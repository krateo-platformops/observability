#!/usr/bin/env python3
"""No default log alert may count a log line that only quotes the alert's own query.

HyperDX writes the whole query of an alert into its own log at each check, ClickHouse writes the query of a failed one, and a program that talks
about an alert repeats its text. A where that searches the raw Body for a fixed text finds that text in every such line. So, for every entry of
defaultAlerts.alerts in charts/krateo-observability/values.yaml whose where searches Body, one of these must hold:
  - nothing it searches for is found in a line that quotes the where (an anchored pattern, a pattern that cannot match its own source);
  - the where leaves the programs that log queries out by name (ServiceName NOT IN with every name of QUERY_LOGGERS);
  - the search is only the fast filter in front of an exact field: hasAllTokens or hasToken, and a JSONExtractString(Body, ...) in the same where
    that is compared with a value; or the filter stands directly in front of an anchored match on Body (hasAllTokens(...) AND match(Body, '^...')).
There is no list of exceptions. Read from the text; tests/alerts-own-text-docker.py runs the rendered wheres over such lines in ClickHouse.

Run: python3 hack/check-alert-own-text.py [repo-root]      python3 hack/check-alert-own-text.py --self-test
Exit 0 = no alert counts its own text.
"""
import json
import pathlib
import re
import sys

import yaml

VALUES = "charts/krateo-observability/values.yaml"
QUERY_LOGGERS = ("krateo-clickstack", "krateo-clickstack-clickhouse-clickhouse", "krateo-alert-provider", "autopilot")
TEXT = r"'((?:[^'\\]|\\.|'')*)'"
BODY = r"(?:lower\(\s*Body\s*\)|Body)"
FIND = re.compile(r"\b(position|positionCaseInsensitive|match|like|ilike|countSubstrings)\(\s*" + BODY + r"\s*,\s*" + TEXT, re.I)
LIKE = re.compile(r"\b" + BODY + r"\s+(I?LIKE)\s+" + TEXT, re.I)
TOKENS = re.compile(r"\b(hasAllTokens|hasAnyTokens|hasToken|hasTokenCaseInsensitive|multiSearchAny\w*)\(\s*" + BODY, re.I)
EXACT = re.compile(r"JSONExtractString\(Body,[^()]*\)\s*(?:=\s*'|IN\s*\()|match\(JSONExtractString\(Body,[^()]*\),\s*'\^")
# a token search joined by AND to an anchored pattern right behind it: only a line that begins with the text counts, and a line that quotes a query does not begin with it
IN_FRONT = re.compile(r"hasAllTokens\(lower\(Body\), \[[^\[\]]*\]\) AND (?=match\(Body, '\^(?:[^'\\]|\\.|'')*'\)(?:\)| AND | OR |$))")
# a call on the raw Body that none of the three above reads would pass unseen: it is an error, so that this check is taught about it
OTHER = re.compile(r"\b(?!JSON|isValidJSON)([A-Za-z]\w*)\(\s*(?:lower\(\s*)?Body\b")
KNOWN = {"position", "positioncaseinsensitive", "match", "like", "ilike", "countsubstrings", "hasalltokens", "hasanytokens", "hastoken", "hastokencaseinsensitive",
         "lower", "substring", "length", "if", "simplejsonhas", "cityhash64"}


def unquote(t):
    return re.sub(r"\\(.)", r"\1", t.replace("''", "'"))


def quoting_lines(where):
    """The lines of the programs above that hold the where: as JSON, and as plain text."""
    return [json.dumps({"level": 30, "chartConfig": {"where": where}, "msg": "Received alert metric [saved_search source]"}),
            "2026.12.24 10:00:00.123456 [ 77 ] {0f} <Error> executeQuery: Code: 60. DB::Exception: (in query: SELECT count() FROM otel_logs WHERE (" + where + "))"]


def found(kind, text, line):
    kind = kind.lower()
    if kind == "match":
        return re.search(text, line) is not None
    if kind.endswith("like"):
        rx = "".join(".*" if c == "%" else "." if c == "_" else re.escape(c) for c in text)
        return re.fullmatch(rx, line, re.S | (re.I if kind == "ilike" else 0)) is not None
    return text.lower() in line.lower() if kind == "positioncaseinsensitive" else text in line


def judge(name, where):
    """The problems of one where, as strings."""
    out = []
    unknown = sorted({f for f in OTHER.findall(where) if f.lower() not in KNOWN and not f.lower().startswith("multisearchany")})
    if unknown:
        out.append(f"{name}: {', '.join(unknown)}(Body ...) is not known to this check: say in hack/check-alert-own-text.py how it reads the text")
    m = re.search(r"ServiceName NOT IN \(([^()]*)\)", where)
    if m and all(f"'{s}'" in m[1] for s in QUERY_LOGGERS):
        return out
    lines = quoting_lines(where)
    for kind, text in FIND.findall(where) + LIKE.findall(where):
        if any(found(kind, unquote(text), l) for l in lines):
            out.append(f"{name}: {kind}(Body, '{text[:70]}') also finds the alert's own query in a log line. Compare the program's own field "
                       "(JSONExtractString(Body, 'msg') = '...'), or anchor the pattern")
    if TOKENS.search(IN_FRONT.sub("", where)) and not EXACT.search(where):
        out.append(f"{name}: a token search in Body with no exact field behind it also finds the alert's own query in a log line")
    return out


def raw_searches(path, text):
    return [f"{path}:{i}: a search in the raw Body also finds the alert's own query in a log line. Compare a field of the program's line"
            for i, line in enumerate(text.split("\n"), 1) if FIND.search(line) or LIKE.search(line) or TOKENS.search(line)
            or any(f.lower() not in ("lower", "length") for f in OTHER.findall(line))]


def self_test():
    S = "a program and its own sentence"
    logs = "ResourceAttributes['telemetry.source'] = '' AND "
    names = ", ".join(f"'{s}'" for s in QUERY_LOGGERS)
    sent = S
    cases = [
        ("a fixed text anywhere", logs + f"position(Body, '{sent}') > 0", 1),
        ("the same, any case", logs + f"positionCaseInsensitive(Body, '{sent.upper()}') > 0", 1),
        ("a fixed text behind a token filter", logs + f"hasAllTokens(lower(Body), ['own', 'sentence']) AND position(Body, '{sent}') > 0", 2),
        ("a pattern without an anchor", logs + "match(Body, 'own sentence')", 1),
        ("LIKE", logs + "Body LIKE '%own sentence%'", 1),
        ("tokens only", logs + "hasAllTokens(lower(Body), ['own', 'sentence'])", 1),
        ("an unknown function", logs + "ngramSearch(Body, 'own sentence') > 0", 1),
        ("one name of the list missing", f"ServiceName NOT IN ({names.rsplit(', ', 1)[0]}) AND position(Body, 'own sentence') > 0", 1),
        ("the programs left out by name", f"ServiceName NOT IN ({names}) AND position(Body, 'own sentence') > 0", 0),
        ("an exact field", logs + "hasAllTokens(lower(Body), ['own', 'sentence']) AND JSONExtractString(Body, 'msg') = 'own sentence'", 0),
        ("an anchored pattern beside it", logs + "(JSONExtractString(Body, 'msg') = 'own sentence' OR match(Body, '^[0-9/]+ WARN own sentence( |$)'))", 0),
        ("tokens in front of an anchored pattern", logs + "hasAllTokens(lower(Body), ['own', 'sentence']) AND match(Body, '^own sentence( |$)')", 0),
        ("tokens OR an anchored pattern", logs + "(hasAllTokens(lower(Body), ['own', 'sentence']) OR match(Body, '^own sentence( |$)'))", 1),
        ("tokens in front of a pattern without an anchor", logs + "hasAllTokens(lower(Body), ['own', 'sentence']) AND match(Body, 'own sentence')", 2),
        ("tokens in front of an anchored pattern that must not match", logs + "hasAllTokens(lower(Body), ['own', 'sentence']) AND match(Body, '^own sentence') = 0", 1),
        ("one such pair, and tokens alone beside it", logs + "(hasAllTokens(lower(Body), ['own']) AND match(Body, '^own sentence') OR hasAllTokens(lower(Body), ['sentence']))", 1),
        ("a pattern that cannot match its source", "match(Body, 'eyJ[A-Za-z0-9._-]{20,}')", 0),
        ("no search in Body", "ServiceName = 'x'", 0),
    ]
    bad = 0
    for label, where, want in cases:
        got = judge("x", where)
        ok = len(got) == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {label}: {len(got)} finding(s), want {want}" + ("" if ok else f" {got}"))
    for label, line, want in (("a template with a search in the text", "  where: {{ printf \"position(Body, 'failed') > 0\" | quote }}", 1),
                              ("a template that compares a field", "  where: {{ printf \"JSONExtractString(Body, 'event') = 'x'\" | quote }}", 0)):
        got = raw_searches("t.yaml", line)
        bad += len(got) != want
        print(f"{'ok  ' if len(got) == want else 'FAIL'} {label}: {len(got)} finding(s), want {want}")
    return 1 if bad else 0


def main():
    if "--self-test" in sys.argv[1:]:
        return self_test()
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = yaml.safe_load((root / VALUES).read_text())["defaultAlerts"]["alerts"]
    wheres = [(a["name"], a["where"]) for a in alerts if a.get("where")]
    wheres += [(f"{a['name']} ({form})", a[form]["where"]) for form in ("fromContainerLogs", "fromMaintenanceSync") for a in alerts if (a.get(form) or {}).get("where")]
    body = [w for _, w in wheres if re.search(r"\bBody\b", w)]
    problems = [p for n, w in wheres for p in judge(n, w)]
    if len(body) < 20:
        print(f"FAIL only {len(body)} wheres read Body: the list was not read")
        return 1
    # the other charts write their alerts in templates: no search in the raw Body at all, only fields
    others = [f for f in sorted(root.glob("charts/*/templates/**/*.yaml")) if "/krateo-observability/" not in f.as_posix() and re.search(r"^kind: Alert$", f.read_text(), re.M)]
    for f in others:
        problems += raw_searches(f.relative_to(root), f.read_text())
    if len(others) < 5:
        print(f"FAIL only {len(others)} alert templates of other charts found")
        return 1
    for p in problems:
        print("FAIL " + p)
    print(f"check-alert-own-text: {len(others)} alert templates of other charts, {len(wheres)} wheres, {len(body)} read Body, {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
