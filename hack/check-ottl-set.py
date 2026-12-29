#!/usr/bin/env python3
"""No `set` of the collectors writes a value that can be missing.

In a transform statement `set(target, source)` a source that is not there (an attribute the record lacks, a key a JSON text lacks) is WRITTEN: an attribute
or a body that had a value is emptied, and one that was not there is added with an empty value. (Until collector 0.158 such a `set` did nothing.) So a
source that can be missing needs a condition that says it is there, in the statement's own `where` or as the only entry of its group's `conditions`.

Every statement of every transform processor, in every shape the collector charts render (hack/collector_shapes.py), is read:
  - a literal (also a trace or span id written out, TraceID(0x00...)), or a converter that refuses a missing argument (the statement is then skipped: ToLowerCase, Split, Substring, SHA256, ParseJSON, ...), is fine;
  - String(), Int() and Double() hand a missing argument on, so their argument is looked at;
  - a key (attributes["x"], cache["x"]["y"], resource.attributes["x"], body["x"], ...) and the body need one of: `<source> != nil`, IsString, IsList, IsMap, IsInt,
    IsBool, IsDouble or IsMatch of it (also of its String()), `<source> == <literal>`, and for a list entry [n] a `Len(<list>) > n`;
    `<source> != ""` is NOT one: it holds for a missing source;
  - a converter this file does not know is refused, so that somebody looks it up.
A statement that is right without a condition stands in ALLOWED with its reason; an entry that matches nothing is refused too.
Also: no row sets the resource or the scope, and no statement group sets something else the rows of a packet share (a metric, a span for its events) and reads it: a row's statement writes only the row itself.
The Krateo build that otel-collector-deployment runs has the old `set`; its statements are read all the same.
Needs helm. Run: python3 hack/check-ottl-set.py [repository root]"""
import pathlib
import re
import sys

from collector_shapes import SHAPES, collector_docs, relays

REFUSES_MISSING = {"Concat", "Split", "Substring", "ToLowerCase", "ToUpperCase", "SHA256", "ParseJSON", "ExtractPatterns", "Len", "IsMatch", "Time", "Now", "UnixNano", "UnixMilli",
                   "ToKeyValueString", "Trim", "Format"}  # Concat writes the text <nil> for a missing part, on every version
HANDS_ON = {"String", "Int", "Double"}
NEVER_MISSING = {"event_name", "name", "description", "unit", "version", "severity_text", "severity_number", "kind", "time", "observed_time", "time_unix_nano", "observed_time_unix_nano",
                 "trace_id", "span_id", "trace_id.string", "span_id.string", "status.message", "status.code", "metric.name", "type", "true", "false"}
# (processor, start of the statement, why it is right without a condition)
ALLOWED = [
    ("otel-collector-daemonset", r"^transform/address-minimise", r'^set\(cache\["[a-z]+[0-9]*t"\], String\((?:cache|attributes)\[',
     "the working copy of an address: missing, it reads as nil in every later condition, and the result was set to the placeholder ::/0 before"),
    ("otel-collector-daemonset", r"^transform/gateway-audit$", r'^set\(attributes\["krateo\.audit\.incomplete"\], cache\["gaps"\]\) where cache\["gaps"\] != ""$',
     "the list of gaps is set to an empty text first, in the same group and without a condition"),
]
NO_SET = {("otel-collector-deployment", "default"), ("otel-collector-export", "ci values")}  # shapes whose transforms set nothing
fails = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        fails.append(msg)


def scan(s, stop):
    """Split s at the top-level places where stop(s, i) gives a length > 0: outside quotes and brackets."""
    out, depth, i, start = [], 0, 0, 0
    while i < len(s):
        c = s[i]
        if c == '"':
            i += 1
            while i < len(s) and s[i] != '"':
                i += 2 if s[i] == "\\" else 1
            i += 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0:
            n = stop(s, i)
            if n:
                out.append(s[start:i])
                i += n
                start = i
                continue
        i += 1
    out.append(s[start:])
    return [x.strip() for x in out]


def word(w):
    return lambda s, i: len(w) + 2 if s[i:i + 1].isspace() and s[i + 1:i + 1 + len(w)] == w and s[i + 1 + len(w):i + 2 + len(w)].isspace() else 0


def comma(s, i):
    return 1 if s[i] == "," else 0


def squeeze(e):
    """An expression without the blanks outside its quotes."""
    return "".join(p if k % 2 else re.sub(r"\s+", "", p) for k, p in enumerate(re.split(r'("(?:[^"\\]|\\.)*")', e)))


def whole(e):
    """True when the brackets around e enclose all of it."""
    return e.startswith("(") and e.endswith(")") and len(scan(e[1:-1] + " ", lambda s, i: 0)) == 1 and closes_last(e)


def closes_last(e):
    depth, i = 0, 0
    while i < len(e):
        if e[i] == '"':
            i += 1
            while e[i] != '"':
                i += 2 if e[i] == "\\" else 1
        elif e[i] in "([{":
            depth += 1
        elif e[i] in ")]}":
            depth -= 1
            if depth == 0:
                return i == len(e) - 1
        i += 1
    return False


def conjuncts(cond):
    cond = cond.strip()
    while whole(cond):
        cond = cond[1:-1].strip()
    if len(scan(cond, word("or"))) > 1:
        return []
    parts = scan(cond, word("and"))
    return [c for p in parts for c in conjuncts(p)] if len(parts) > 1 else [squeeze(cond)] if cond else []


LITERAL = re.compile(r'^(?:"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?|true|false|[A-Z][_0-9A-Z]+|(?:TraceID|SpanID)\(0x[0-9a-fA-F]+\))$')


def guarded(e, facts):
    names = (e, f"String({e})")
    for f in facts:
        for n in names:
            if f in (f"{n}!=nil", f"nil!={n}") or f.startswith(f"IsMatch({n},") or f in (f"IsString({n})", f"IsList({n})", f"IsMap({n})", f"IsInt({n})", f"IsBool({n})", f"IsDouble({n})"):
                return True
            if f.startswith(n + "==") and LITERAL.match(f[len(n) + 2:]):
                return True
    m = re.fullmatch(r"(.*)\[(\d+)\]", e)
    if m:
        for f in facts:
            g = re.fullmatch(re.escape(f"Len({m.group(1)})>") + r"(\d+)", f)
            if g and int(g.group(1)) >= int(m.group(2)):
                return True
    return False


def missing(e, facts):
    """What in the source e can be missing under the facts: a list of texts, empty when nothing can."""
    e = squeeze(e)
    if LITERAL.match(e) or e in NEVER_MISSING or re.sub(r"^(?:log|span|spanevent|metric|datapoint|resource|scope|instrumentation_scope)\.", "", e) in NEVER_MISSING:
        return []
    if e == "nil":
        return ["nil"]
    if e.startswith("[") or e.startswith("{"):
        return []
    m = re.match(r"^([A-Z][A-Za-z0-9]*)\(", e)
    if m and closes_last(e):
        if m.group(1) in HANDS_ON:
            return missing(scan(e[m.end():-1], comma)[0], facts)
        return [] if m.group(1) in REFUSES_MISSING else [f"{m.group(1)}() is not known to this check"]
    return [] if guarded(e, facts) else [e]


def faults(statement, conditions=()):
    """What a statement can write that is missing; None when it is not a set."""
    head = scan(" ".join(statement.split()), word("where"))
    if not head[0].startswith("set("):
        return None
    args = scan(head[0][4:-1], comma)
    if len(args) != 2:
        return [f"not read: {statement[:80]}"]
    facts = conjuncts(head[1]) if len(head) > 1 else []
    if len(conditions) == 1:
        facts = facts + conjuncts(" ".join(conditions[0].split()))
    return missing(args[1], facts)


def statements(cfg):
    """(processor, statement, the group's conditions) of every transform processor."""
    for pid, p in (cfg.get("processors") or {}).items():
        if pid.split("/")[0] != "transform":
            continue
        for sig in ("log_statements", "trace_statements", "metric_statements"):
            for g in (p or {}).get(sig) or []:
                if isinstance(g, str):
                    yield pid, g, ()
                else:
                    for s in g.get("statements") or []:
                        yield pid, s, tuple(g.get("conditions") or ())


# what the rows of one packet share, by the context a statement runs in
SHARED = {"log": ("resource", "scope", "instrumentation_scope"), "span": ("resource", "scope", "instrumentation_scope"), "metric": ("resource", "scope", "instrumentation_scope"),
          "spanevent": ("resource", "scope", "instrumentation_scope", "span"), "datapoint": ("resource", "scope", "instrumentation_scope", "metric")}
WRITES = r"(?:set|append|merge_maps|flatten|limit|truncate_all|delete_\w+|keep_\w+|replace_\w+)"
SAME_FOR_EVERY_ROW = {  # named exceptions: a deletion that asks for nothing of the row
    'delete_key(resource.attributes,"error_full")', "flatten(resource.attributes)", r'delete_matching_keys(resource.attributes,"(?:^|\\.)error_full(?:\\.|$$)")',
    r'delete_matching_keys(resource.attributes,"(?:^|\\.)error_full(?:\\.|$)")', 'delete_matching_keys(resource.attributes,".*")whereIsMatch(String(resource.attributes),"error_full")'}


def shared_faults(group):
    """The statements of a row's group that change the resource or the scope, which belong in a group of their own context, and those that change something else the rows of a packet
    share while a statement of the same group reads it. A row's statement writes only the row itself; what rows share is written in its own context.
    A group that does not say its context is refused whole: what its statements write cannot be told here."""
    if not isinstance(group, dict) or not group.get("context"):
        return ["a group without a context"]
    names = SHARED.get(group["context"])
    if not names:
        return []
    texts = [squeeze(" ".join(s.split())) for s in group.get("statements") or []]
    out = []
    for i, s in enumerate(texts):
        m = re.match(r"^" + WRITES + r"\(((?:" + "|".join(names) + r")\.[a-z_]+(?:\.[a-z_]+|\[[^\]]*\])*)[,)]", s)
        if m and s not in SAME_FOR_EVERY_ROW:
            path = re.sub(r"^instrumentation_scope", "scope", m.group(1))
            rest = [s[m.end():]] + texts[:i] + texts[i + 1:] + [squeeze(" ".join(c.split())) for c in group.get("conditions") or []]
            if re.match(r"(?:resource|scope)\.", path) or any(path in re.sub(r"\binstrumentation_scope\b", "scope", x) for x in rest):
                out.append(s)
    return out


def controls():
    a, b = 'set(attributes["a"], "x") where instrumentation_scope.name == "s"', 'set(instrumentation_scope.name, "t") where instrumentation_scope.name == "s"'
    check(len(shared_faults({"context": "log", "statements": [a, b]})) == 1 and len(shared_faults({"context": "log", "statements": [a, 'set(scope.name, "t")']})) == 1
          and len(shared_faults({"context": "datapoint", "statements": ['set(metric.name, "t")'], "conditions": ['metric.name == "s"']})) == 1,
          "control: a row that sets the name of the scope or of the metric, which its group reads, is found")
    check(not shared_faults({"context": "log", "statements": ['set(attributes["a"], "x")', 'set(attributes["b"], scope.name)']}) and not shared_faults({"context": "datapoint", "statements": ['set(metric.unit, "t")']}) and not shared_faults({"context": "scope", "statements": [b]}),
          "control: a scope that is only read, a unit nobody in the group reads, and a statement that runs once for each scope, are not")
    check(len(shared_faults({"context": "log", "statements": ['set(scope.version, "t")']})) == 1, "control: a row that sets the scope is found, also when nobody in its group reads it")
    more = ['replace_pattern(resource.attributes["a"], "x", "y")', 'merge_maps(resource.attributes, attributes, "upsert")', 'delete_key(resource.attributes, "a")',
            'delete_matching_keys(scope.attributes, "a")', 'keep_keys(resource.attributes, ["a"])', "flatten(resource.attributes)"]
    check(all(shared_faults({"context": c, "statements": [s]}) for c in ("log", "metric") for s in more[:-1]) and not shared_faults({"context": "log", "statements": more[-1:]})
          and not any(shared_faults({"context": "resource", "statements": [s.replace("resource.", "")]}) for s in more), "control: every other function that changes them is found, in a metric's group too")
    check(shared_faults({"statements": more[:1]}) and shared_faults("set(attributes[\"a\"], \"x\")"), "control: a group that does not say its context is refused")
    bad = ['set(attributes["a"], attributes["b"])', 'set(attributes["a"], attributes["b"]) where attributes["b"] != ""', 'set(attributes["a"], attributes["b"]) where attributes["a"] != nil',
           'set(attributes["a"], attributes["b"]) where attributes["b"] != nil or attributes["c"] != nil', 'set(attributes["a"], String(attributes["b"]))', 'set(attributes["a"], Int(attributes["b"])) where true',
           'set(attributes["a"], cache["j"]["sub"]) where cache["j"] != nil', 'set(body, attributes["b"])', 'set(attributes["a"], body)', 'set(attributes["a"], nil)', 'set(attributes["a"], Unheard(attributes["b"]))',
           'set(attributes["a"], attributes["l"][1]) where Len(attributes["l"]) > 0', 'set(attributes["a"], attributes["b"]) where not (attributes["b"] != nil)',
           'set(attributes["a"], attributes["b"]) where attributes["x"] == "attributes[\\"b\\"] != nil"', 'set(trace_id, TraceID(attributes["b"]))']
    good = ['set(attributes["a"], "x")', 'set(attributes["a"], attributes["b"]) where attributes["b"] != nil', 'set(attributes["a"], attributes["b"]) where (attributes["c"] == nil or true) and (attributes["b"] != nil)',
            'set(attributes["a"], ToLowerCase(attributes["b"]))', 'set(attributes["a"], String(attributes["b"])) where IsMatch(String(attributes["b"]), "a and (b")', 'set(attributes["a"], event_name)',
            'set(attributes["a"], attributes["l"][0]) where Len(attributes["l"]) > 0', 'set(status.message, cache["lbl"])\n  where cache["lbl"]  != nil', 'set(attributes["a"], attributes["b"]) where attributes["b"] == "x"', 'set(span_id, SpanID(0x0000000000000000))']
    check(all(faults(s) for s in bad), f"control: every one of {len(bad)} statements that can write a missing value is found ({[s for s in bad if not faults(s)]})")
    check(all(faults(s) == [] for s in good), f"control: none of {len(good)} safe statements is ({[s for s in good if faults(s)]})")
    s = 'set(attributes["a"], attributes["b"])'
    check(faults(s, ('attributes["b"] != nil',)) == [] and faults(s, ('attributes["b"] != nil', 'attributes["c"] != nil')) != [], "control: the group's condition counts when it is the only one (several are alternatives)")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    controls()
    on_disk = {p.parent.name for p in (root / "charts").glob("otel-collector-*/Chart.yaml")}
    check(on_disk == {s[0] for s in SHAPES}, "every collector chart is looked at")
    used = set()
    for chart, shape, args, _ in SHAPES:
        sets, found, groups, shared = 0, {}, 0, set()
        for cfg in relays(collector_docs(root, chart, args)).values():
            for pid, p in (cfg.get("processors") or {}).items():
                for g in [g for sig in ("log_statements", "trace_statements", "metric_statements") for g in (p or {}).get(sig) or []] if pid.split("/")[0] == "transform" else []:
                    groups += 1
                    shared |= {f"{pid}: {s[:160]}" for s in shared_faults(g)}
            for pid, s, conditions in statements(cfg):
                f = faults(s, conditions)
                if f is None:
                    continue
                sets += 1
                hit = [i for i, (c, p, st, _) in enumerate(ALLOWED) if c == chart and re.search(p, pid) and re.search(st, " ".join(s.split()))]
                used.update(hit if f else [])
                if f and not hit:
                    found[f"{pid}: {' '.join(s.split())[:200]}"] = f
        for k, f in found.items():
            print(f"     {k}\n       can be missing: {', '.join(f)}")
        check((sets > 0) != ((chart, shape) in NO_SET) and not found, f"{chart} [{shape}]: {sets} set statements, {len(found)} can write a missing value")
        check(not shared, f"{chart} [{shape}]: {groups} statement groups, none sets what the rows of a packet share and reads it too {sorted(shared)}")
    stale = [a for i, a in enumerate(ALLOWED) if i not in used]
    check(not stale, f"every entry of ALLOWED is needed ({stale})")
    print(f"{len(fails)} failed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
