#!/usr/bin/env python3
"""The length limits of the agent gateway's access-log row (otel-collector-daemonset 0.1.68), checked on rows of the gateway in two forms.

The folder given as the first argument holds two files of OTLP/JSON requests, one request a line:
  without-new-limits.otlp.jsonl   rows as the gateway writes them with no limit of its own,
  with-planned-limits.otlp.jsonl  the same requests as a gateway writes them with limits of its own (values cut, mcp.session.id as a fingerprint,
                                  mcp.resource.uri without its query, a2a.method as the gateway names it).
The rows are not part of this repository; the test is skipped (exit 0, one line) when the folder is not given.

The chart is rendered and the pipelines logs/gateway, logs/gateway-audit and logs/gateway-audit-excluded run as rendered (as in
tests/gateway-row-bounds-docker.py). Checks:
  1. FIRST FORM. Every bounded text of every row in otel_logs is within its limit (the limit and "...TRUNCATED"), mcp.session.id has the form
     "sha256:" and 16 hex characters, mcp.resource.uri has no query; a text that was longer than its limit is cut and ends with the mark (an error text may instead carry "(detail withheld)" in place of the detail of a parse error).
  2. SECOND FORM. Every attribute of every row is the one that was sent, byte for byte, unless its text is longer than the limit and not already cut;
     the attributes that are changed are listed.
     In both forms a2a.method, a2a.result.kind and a2a.context.id have at most 64 characters: a longer text is its first 52 and the mark, exactly.
  3. Every row is found in otel_logs in both forms (matched by user_agent: fewer is red). Both forms give the same audit record (krateo_audit) for the
     requests that are projected in both; exactly two requests are projected in one form only, len/a2a-empty and len/a2a-missing, each with the a2a.method
     of the two forms written in the test; any other request projected in one form only is red.
  4. CONTROL: with the block of the bounds taken out, the first form's rows keep their full-length texts (the test sees what it looks for).
Run: python3 tests/gateway-field-limits-docker.py SAMPLES-FOLDER [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import importlib.util
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("bounds", HERE / "gateway-row-bounds-docker.py")
B = importlib.util.module_from_spec(spec)
sys.modules["bounds"] = B
spec.loader.exec_module(B)

MARK = B.MARK
LIMITS = B.LIMITS
FILES = ("without-new-limits.otlp.jsonl", "with-planned-limits.otlp.jsonl")
SESSION_FORM = re.compile(r"^sha256:[0-9a-f]{16}$")


def load(path):
    out = []
    for line in path.read_bytes().decode("utf-8", errors="replace").splitlines():
        if line.strip():
            req = json.loads(line)
            lr = req["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
            out.append((B.attrs_of(lr).get("user_agent"), req, lr["timeUnixNano"]))
    return out


def within(key, value):
    n = LIMITS.get(key)
    return n is None or len(value.encode()) <= n + len(MARK)


def in_characters(value):
    """a2a.method, a2a.result.kind and a2a.context.id: 64 characters in all, a longer text keeps 52 and gets the mark"""
    return value if len(value) <= 64 else value[:52] + MARK


def audit_view(rec):
    res, lr = rec
    return {"resource": sorted((k, json.dumps(v, sort_keys=True)) for k, v in B.attrs_of({"attributes": res.get("attributes", [])}).items()),
            "attributes": sorted((k, json.dumps(v, sort_keys=True)) for k, v in B.attrs_of(lr).items()), "body": json.dumps(lr.get("body"), sort_keys=True)}


def main():
    if len(sys.argv) < 2:
        print("SKIP no samples folder given (the rows are not part of the repository)")
        return 0
    folder = pathlib.Path(sys.argv[1])
    root = pathlib.Path(sys.argv[2] if len(sys.argv) > 2 else HERE.parent).resolve()
    first, second = (load(folder / f) for f in FILES)
    assert len(first) == len(second), "the two files hold a different number of rows"
    relay, image = B.render(root)
    print(f"chart {root.name}: {len(B.bounds_blocks(relay['processors']['transform']))} block(s) of the bounds; {len(first)} rows in each form")

    def go(rows, drop, label, size=None):
        B.LABEL = label
        reqs = [(ua, req) for ua, req, _ in rows]
        out, audit, series, log = B.run(image, B.build_config(relay, drop), reqs, min_series=0, key="user_agent", size=size)
        B.check("Everything is ready" in log and not B.errors(log), "the collector started the chart's pipelines without error" + ("" if not B.errors(log) else f": {B.errors(log)[:2]}"))
        B.check(len(out) == len(rows), f"every row reached otel_logs ({len(out)} of {len(rows)})")
        return out, {ua: audit.get(ts) for ua, _, ts in rows}, series

    rows1, audit1, _ = go(first, False, "first form: no limit of the gateway's own")
    rows2, audit2, _ = go(second, False, "second form: limits of the gateway's own")

    for name, rows, one, aud in (("first", first, rows1, audit1), ("second", second, rows2, audit2)):
        ten, aud10, _ = go(rows, False, f"{name} form: ten rows in one request", size=10)
        views = [{ua: r and audit_view(r) for ua, r in x.items()} for x in (aud, aud10)]
        B.check(ten == one and views[0] == views[1], f"the rows and the audit records are the same as with one row in each request ({len(ten)} rows, {sum(v is not None for v in views[1].values())} records)")

    B.LABEL = "first form: no limit of the gateway's own"
    sent1 = {ua: B.attrs_of(req["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]) for ua, req, _ in first}
    over, bad = [], []
    for ua, a in rows1.items():
        for key, n in LIMITS.items():
            if isinstance(a.get(key), str) and not within(key, a[key]):
                bad.append((ua, key, len(a[key].encode())))
            s = sent1[ua].get(key)
            if key != "mcp.resource.uri" and isinstance(s, str) and len(s.encode()) > n and not str(a.get(key, "")).endswith(MARK) and not (key == "error" and "(detail withheld)" in str(a.get(key, ""))):
                over.append((ua, key))
        if a.get("mcp.session.id") is not None:
            B.check(SESSION_FORM.match(a["mcp.session.id"]) is not None, f"1. {ua}: mcp.session.id is {a['mcp.session.id']!r}")
        if a.get("mcp.resource.uri") is not None:
            B.check("?" not in a["mcp.resource.uri"] and within("mcp.resource.uri", a["mcp.resource.uri"]), f"1. {ua}: mcp.resource.uri has no query and is within its limit")
    B.check(not bad, f"1. every bounded text is within its limit ({len(bad)} are not{': ' + str(bad[:3]) if bad else ''})")
    B.check(not over, f"1. every text that was longer than its limit ends with the mark ({len(over)} do not{': ' + str(over[:3]) if over else ''})")
    cut_keys = sorted({(ua, k) for ua, a in rows1.items() for k in LIMITS if k in a and isinstance(a[k], str) and a[k].endswith(MARK) and len(str(sent1[ua].get(k, "")).encode()) > LIMITS[k]})
    B.check(len(cut_keys) >= 6, f"1. the rows that carry a long text were cut ({len(cut_keys)} texts: {', '.join(f'{u}:{k}' for u, k in cut_keys)})")

    B.LABEL = "second form: limits of the gateway's own"
    sent2 = {ua: B.attrs_of(req["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]) for ua, req, _ in second}
    changed = []
    for ua, a in rows2.items():
        for key, v in sent2[ua].items():
            if key in ("t",):
                continue
            if a.get(key) != v:
                changed.append((ua, key))
        for key in a:
            if key not in sent2[ua] and not key.startswith(("krateo", "k8s", "event")):
                changed.append((ua, key + " (added)"))
    for form, sent, rows in (("first", sent1, rows1), ("second", sent2, rows2)):
        texts = [(ua, k, a[k], rows[ua].get(k)) for ua, a in sent.items() if ua in rows for k in B.FREE if isinstance(a.get(k), str)]
        wrong = [(ua, k, str(got)[-24:]) for ua, k, v, got in texts if got != in_characters(v)]
        long = [f"{ua}:{k}" for ua, k, v, _ in texts if len(v) > 64]
        B.check(not wrong and len(long) >= 1, f"2. {form} form: the a2a texts have at most 64 characters, a longer one is its first 52 and the mark ({len(texts)} texts, longer: {long}, wrong: {wrong[:3]})")
    allowed = [c for c in changed if c[1] in LIMITS]
    other = [c for c in changed if c[1] not in LIMITS and not (c[1] in B.FREE and len(sent2[c[0]][c[1]]) > 64)]  # the a2a texts are judged above, exactly
    B.check(not other, f"2. every attribute that is not a bounded text is the one that was sent ({len(other)} differ{': ' + str(other[:4]) if other else ''})")
    for ua, key in allowed:
        v = sent2[ua][key]
        B.check(len(v.encode()) > LIMITS[key] and not (v.endswith(MARK) and len(v.encode()) <= 4 * LIMITS[key] + 12) and (rows2[ua][key].endswith(MARK) or (key == "error" and "(detail withheld)" in rows2[ua][key])),
                f"2. {ua}: {key} changed because it was {len(v.encode())} bytes (limit {LIMITS[key]}) and was cut to {len(rows2[ua][key].encode())}")
    print("INFO second form: attributes the chart changed: " + (", ".join(f"{u}:{k}" for u, k in changed) or "none"))

    B.LABEL = "both forms"
    for (ua1, _, _), (ua2, _, _) in zip(first, second):
        assert ua1 == ua2, f"the rows are not in the same order ({ua1} / {ua2})"
    matched = [ua for ua, _, _ in first if ua in rows1 and ua in rows2]
    B.check(len(first) > 0 and len(matched) == len(first), f"3. matched {len(matched)} of {len(first)} rows by user_agent in otel_logs, in both forms")
    # the two rows whose audit record differs between the forms, by name, with the exact difference: the second form writes a2a.method as the gateway names it
    ONE_SIDED = {"len/a2a-empty": ("second", "", "unknown"),    # first form: empty method, counted as excluded; second form: "unknown", projected
                 "len/a2a-missing": ("first", "unknown", None)}  # first form: "unknown", projected; second form: no method, excluded
    one_sided = []
    for ua, _, _ in first:
        a1, a2 = audit1.get(ua), audit2.get(ua)
        if a1 is None and a2 is None:
            B.check(True, f"3. {ua}: no audit record in either form")
        elif a1 is None or a2 is None:
            one_sided.append(ua)
            side = "second" if a1 is None else "first"
            want = ONE_SIDED.get(ua)
            B.check(want is not None and want == (side, sent1[ua].get("a2a.method"), sent2[ua].get("a2a.method")),
                    f"3. {ua}: an audit record in the {side} form only (a2a.method sent {sent1[ua].get('a2a.method')!r} / {sent2[ua].get('a2a.method')!r}); expected {want}")
        else:
            B.check(audit_view(a1) == audit_view(a2), f"3. {ua}: the audit record is the same in both forms")
    B.check(sorted(one_sided) == sorted(ONE_SIDED), f"3. exactly the rows {sorted(ONE_SIDED)} are projected in one form only (found {sorted(one_sided)})")
    B.check(sum(1 for ua, _, _ in first if audit1.get(ua) and audit2.get(ua)) >= 6, "3. at least 6 requests are projected in both forms")

    rows3, _, _ = go(first, True, "control: the block of the bounds taken out")
    longs = [(ua, k) for ua, a in rows3.items() for k in LIMITS if isinstance(a.get(k), str) and len(a[k].encode()) > LIMITS[k] + 12]
    B.check(len(longs) >= 6, f"4. without the block the long texts are stored whole ({len(longs)} texts)")
    B.check(rows3.get("len/a2a-long", {}).get("a2a.method") == sent1["len/a2a-long"]["a2a.method"], "4. without the block the a2a method is stored whole")
    B.check(any(not SESSION_FORM.match(a.get("mcp.session.id", "sha256:0000000000000000")) for a in rows3.values()), "4. without the block the session id is stored as sent")

    print(f"\n{len(B.FAILS)} failed")
    return 1 if B.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
