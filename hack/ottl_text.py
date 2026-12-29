"""The two ways to write a path in a transform statement: with the context of its group (log.attributes["a"]) and without (attributes["a"]).

otel-collector-daemonset renders the long form (templates/_context-prefix.tpl). Tests and checks that look for a statement by its text read the short form, which is how
the chart's values and templates are written, and what they give a collector to run is the long form again:
  load(text)   a rendered config, every statement in the short form
  dump(cfg)    a config as text, every statement in the long form; what already has a context keeps it
  short(cfg), full(cfg)   the same on a config that is loaded; a copy is given back
Conditions are left as they are: the collector reads them in the short form only.

This is written apart from the template: a loop over the characters, not its patterns. The two must agree, and tests/collector-startup-lines-docker.py holds both against
the text that the collector itself makes.

Run: python3 hack/ottl_text.py    the self-test
"""
import copy
import sys

CONTEXTS = ("log", "span", "spanevent", "metric", "datapoint", "scope", "instrumentation_scope", "resource", "otelcol")
WORDS = ("where", "and", "or", "not", "nil", "true", "false")
KEYS = ("log_statements", "metric_statements", "trace_statements")


def pieces(text):
    """[(kind, text)] of a statement; kind is "path" for the first part of a path up to a bracket or a blank, "other" for everything else."""
    out, i, n = [], 0, len(text)
    while i < n:
        c, start = text[i], i
        if c == '"':
            i += 1
            while text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            out.append(("other", text[start:i]))
        elif c.isalnum() or c in "_.":
            while i < n and (text[i].isalnum() or text[i] in "_."):
                i += 1
            word, rest = text[start:i], text[i:].lstrip()
            named = rest.startswith("=") and not rest.startswith("==")
            path = c.isalpha() and c.islower() and not text[i:i + 1] == "(" and not named and word not in WORDS
            out.append(("path" if path else "other", word))
        else:
            out.append(("other", c))
            i += 1
    return out


def lengthen(statement, context):
    return "".join(f"{context}.{x}" if kind == "path" and not ("." in x and x.split(".")[0] in CONTEXTS) else x for kind, x in pieces(statement))


def shorten(statement, context):
    return "".join(x[len(context) + 1:] if kind == "path" and x.startswith(context + ".") else x for kind, x in pieces(statement))


def _each(cfg, change):
    cfg = copy.deepcopy(cfg)
    for pid, p in ((cfg or {}).get("processors") or {}).items():
        if pid.split("/")[0] != "transform" or not isinstance(p, dict):
            continue
        for key in KEYS:
            for g in p.get(key) or []:
                if isinstance(g, dict) and g.get("context") and g.get("statements"):
                    g["statements"] = [change(s, g["context"]) for s in g["statements"]]
    return cfg


def short(cfg):
    return _each(cfg, shorten)


def full(cfg):
    return _each(cfg, lengthen)


def load(text):
    import yaml
    return short(yaml.safe_load(text))


def dump(cfg):
    import yaml
    return yaml.safe_dump(full(cfg), sort_keys=False)


CASES = [  # context, short, long
    ("log", 'set(attributes["a"], "x")', 'set(log.attributes["a"], "x")'),
    ("log", 'set(body, "panic: attributes[\\"b\\"] == nil") where body.string == nil', 'set(log.body, "panic: attributes[\\"b\\"] == nil") where log.body.string == nil'),
    ("log", 'set(cache["j"], ParseJSON(body)) where IsMatch(body, "^{") and not (resource.attributes["a"] == "x" or severity_number >= SEVERITY_NUMBER_INFO)',
     'set(log.cache["j"], ParseJSON(log.body)) where IsMatch(log.body, "^{") and not (resource.attributes["a"] == "x" or log.severity_number >= SEVERITY_NUMBER_INFO)'),
    ("span", 'set(status.message, attributes["l"][0]) where span_id != SpanID(0x0000000000000000)', 'set(span.status.message, span.attributes["l"][0]) where span.span_id != SpanID(0x0000000000000000)'),
    ("datapoint", 'set(attributes["n"], metric.name) where attributes["x"]==1.5', 'set(datapoint.attributes["n"], metric.name) where datapoint.attributes["x"]==1.5'),
    ("log", 'replace_pattern(attributes["a"], "x", "y", replacementFormat = "z")', 'replace_pattern(log.attributes["a"], "x", "y", replacementFormat = "z")'),
    ("scope", 'set(name, "")', 'set(scope.name, "")'),
    ("resource", "flatten(attributes)", "flatten(resource.attributes)"),
]


def self_test():
    bad = [(c, s) for c, s, f in CASES if lengthen(s, c) != f or shorten(f, c) != s or lengthen(f, c) != f or shorten(s, c) != s]
    cfg = {"processors": {"transform/a": {"log_statements": [{"context": "log", "conditions": ["body != nil"], "statements": ["set(body, 1)"]}]}, "filter": {"logs": {"log_record": ["body == nil"]}}}}
    want = {"processors": {**cfg["processors"], "transform/a": {"log_statements": [{"context": "log", "conditions": ["body != nil"], "statements": ["set(log.body, 1)"]}]}}}
    if full(cfg) != want or short(want) != cfg:
        bad.append("a config")
    print(f"{'FAIL' if bad else 'ok  '} {len(CASES)} statements and a config, there and back {bad or ''}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(self_test())
