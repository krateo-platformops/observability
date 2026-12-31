#!/usr/bin/env python3
"""How lines read from the log files are joined and which are kept: the gateway proxy's container, and containers that write only JSON lines (otel-collector-daemonset 0.1.73).

The chart is rendered and its `logs` pipeline runs as rendered, in the pinned collector image, over log files as the kubelet writes them. The ClickHouse exporter
becomes a file exporter; k8sattributes, which needs a cluster, is left out. Every planted text is made up.
  1. a text with 5, 150 or 1,200 line breaks in the proxy's log is one row, nothing of its further lines is stored, and the line after it is a row of its own;
     the same with empty lines, for two proxies at once, and when the text is above the limit of an entry (two rows);
  2. a line of stderr between the lines stays by itself, as written; a further line that has a shorter time than the proxy writes is part of the text;
  3. the proxy's recorded lines (agentgateway 1.8.1, JSON format, every kind of line) are one row each, with their own level and every field that is not masked;
     the recorded line of a text with a break is one row;
  4. in a container of config.jsonOnlyContainers a line of 150 or 300 KiB, which the file reader splits, stores its first part only, also when the later part
     begins with two spaces or with }; a crash report and a plain line are "text not stored, not a JSON line", without severity;
     the phrases such a row names: tests/json-only-alerts-docker.py; a line that begins with two spaces or } is joined to the JSON line before it: it is not
     stored, and no phrase in it is named (docs/configuration.md says so);
  5. there an ordinary line at each level is stored byte for byte; the same lines in another container are stored as without the rule;
  6. CONTROLS: without the join step there is a row for each line; without either of the two groups the planted texts are stored;
  7. the list: a name that is not a container's, the proxy's own and null are refused; an empty list takes the rule out.
Run: python3 tests/console-entries-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import importlib.util
import json
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hack"))
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

spec = importlib.util.spec_from_file_location("scripts", HERE / "script-output-docker.py")
so = importlib.util.module_from_spec(spec)
spec.loader.exec_module(so)  # the log files, the pipeline and the reading of the output
gw = so.gw

FIXTURE = HERE / "fixtures/agentgateway-1.8.1-json.log.jsonl"
KEY = "opentelemetry-collector.config.jsonOnlyContainers"
GONE, CUT, W = "text not stored, not a JSON line", "(text not stored)", gw.W
P = "PLANTED"
PART = 7 * 16384  # what the file reader passes on at once: the runtime's parts of 16 KiB, until there are more than 100 KiB
MASKED = ("http.path", "referer", "source_xff", "mcp.session.id")
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


# ------------------------------------------------------------------------------------------------------------------------- the proxy --
FIRST, LAST = gw.REQ + "duration=3ms", gw.text("info", "proxy", "the next line", "a=1")
OUT = lambda lines: [("stdout", x) for x in lines]


def broken(tag, n):
    return OUT([FIRST] + [f"{P}-{tag}-{i} made up" for i in range(n)] + [LAST])


ONE = [f"{FIRST}\n{W}", LAST]
RECORDED = FIXTURE.read_text().splitlines()
SPLIT = [f"{gw.TS}\tinfo\trequest gateway=default/default listener=listener0 http.status=200 gen_ai.tool.name=zqv", '{"made_up":"line"}', f' mcp.session.id={P}-SID duration=0ms path="/mcp"']
# case -> (the lines with their stream, the rows stored)
PROXY = {
    "breaks-5": (broken("five", 5), ONE), "breaks-150": (broken("hundred", 150), ONE), "breaks-1200": (broken("thousand", 1200), ONE),
    "breaks-empty": (OUT([FIRST] + [""] * 1200 + [LAST]), ONE),
    "above-limit": (OUT([FIRST] + [f"{P}-big-{i} " + "z" * 10000 for i in range(20)] + [LAST]), [f"{FIRST}\n{W}", W, LAST]),
    "stderr": (OUT([FIRST, f"{P}-before"]) + [("stderr", "a note on stderr")] + OUT([f"{P}-after", LAST]), sorted(ONE + ["a note on stderr"])),
    "short-time": (OUT([FIRST, f"2026-12-24T23:12:14Z\tinfo\t{P}-short\tx", f"2026-12-24T23:12:14.023Z\tinfo\t{P}-milli\tx", f'{{"level":"info","time":"2026-12-24T23:12:14.023Z","x":"{P}-json"}}', LAST]), ONE),
    "recorded-split": (OUT(SPLIT + [LAST]), [f"{SPLIT[0]}\n{W}", LAST]),
}


# ----------------------------------------------------------------------------------------------------- containers that write only JSON --
def long_line(tag, size, at="z"):
    """A line of the assistants' runtime with a long value; `at` stands exactly where the file reader's second part begins."""
    head = so.zap("error", "agent/agent.go:1", "made up", ("note", "\0"))
    start, end = head.split("\\u0000")
    fill = "z" * (PART - len(start)) + at + f"{P}-{tag} "
    return start + fill + "z" * (size - len(start) - len(fill) - len(end)) + end


LEVELS = [so.zap(x, "x/x.go:1", "an ordinary line", ("n", 1), ("text", "a \"quoted\" word\nand a break")) for x in ("debug", "info", "warn", "error")]
PANIC = [f"panic: {P}-panic", "goroutine 1 [running]:", "main.main()", f"\t/src/main.go:1 +0x1 {P}-panic"]
# case -> (the lines, the rows stored; None: looked at below)
JSON_ONLY = {
    "long-150": ([long_line("long150", 150 * 1024)], None), "long-300": ([long_line("long300", 300 * 1024)], None),
    "long-spaces": ([long_line("spaces", 130 * 1024, "  ")], None), "long-brace": ([long_line("brace", 130 * 1024, "}")], None),
    "panic": (PANIC, [GONE + '; it contains "panic: "'] + [GONE] * 3), "plain": ([f"a plain line {P}-plain"], [GONE]), "looks-alike": ([f'{{"msg":"{P}-alike","level":"error"}}'], [GONE]),
    "joined": ([LEVELS[1], f"  panic: {P}-joined", f"}} fatal error: {P}-joined", LEVELS[2]], [f"{LEVELS[1]}\n{CUT}", LEVELS[2]]),
    "levels": (LEVELS, LEVELS),
}


def files():
    """[(case, folder, lines with stream)]: the proxy's cases for two proxies, the others for a container of the list and for one that is not."""
    out = [(f"{tag}/{c}", where.replace("1111/", f"{i:04d}/").replace("2222/", f"{i:04d}/"), lines) for tag, where in gw.PODS.items() for i, (c, (lines, _)) in enumerate(PROXY.items())]
    out += [("edge/recorded", gw.PODS["edge"].replace("1111/", "9999/"), OUT(RECORDED))]
    return out + [(f"{cont}/{c}", so.folder("agents", f"helper-{k}{i}", cont, 100 * k + i), OUT(lines)) for k, cont in enumerate(("kagent", "app"), 5) for i, (c, (lines, _)) in enumerate(JSON_ONLY.items())]


def run(image, relay, transform):
    """-> ({case: [(resource, record)]}, everything written as text, the collector's log)"""
    c = gw.Collector(image, so.agent_config(relay, transform))
    try:
        gw.time.sleep(3)  # a file that appears after the start is read from its beginning
        case_of = {}
        for n, (case, where, lines) in enumerate(files()):
            d = c.work / "pods" / where
            d.mkdir(parents=True)
            (c.work / "new.log").write_text("".join(gw.cri(stream, x, n + 1) for stream, x in lines))
            (c.work / "new.log").rename(d / "0.log")  # the whole file appears at once
            case_of[f"/var/log/pods/{where}/0.log"] = case
        last, quiet, end = -1, gw.time.monotonic(), gw.time.monotonic() + 180
        while gw.time.monotonic() - quiet < 15 and gw.time.monotonic() < end:  # the receiver holds the last entry of a file for 5 seconds
            got = len(gw.records(c.work / "out" / "files.jsonl"))
            if got != last:
                last, quiet = got, gw.time.monotonic()
            gw.time.sleep(1)
        by = {}
        for res, lr in gw.records(c.work / "out" / "files.jsonl"):
            by.setdefault(case_of.get(lr["attributes"].get("log.file.path"), "?"), []).append((res, lr))
        return by, "".join(x.read_text() for x in sorted((c.work / "out").glob("*.jsonl"))), c.log()
    finally:
        c.close()


def json_only(block):
    return any('"^(?:kagent)$"' in x for x in block.get("conditions") or [])


def without(tr, which):
    """The transform without the JSON-only groups named by their position (0: the row, 1: after the line break)."""
    ours = [b for b in tr["log_statements"] if json_only(b)]
    drop = [ours[i] for i in which]
    return so.changed(tr, lambda gs: [g for g in gs if g not in drop])


def show(b):
    return f"{len(b)} row(s), lengths {[len(x) for x in b][:5]}, first {str(b[:3])[:260]}"


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    relay, image = gw.daemonset(root)
    tr = relay["processors"]["transform"]
    check(sum(map(json_only, tr["log_statements"])) == 2, "the chart renders two groups for the containers of the list")
    got, raw, log = run(image, relay, tr)
    bad = [x for x in log.splitlines() if "\terror\t" in x]
    check(not bad and "?" not in got, f"the collector ran the chart's pipeline without an error {bad[:1]}")
    for tag in gw.PODS:
        for case, (_, stored) in PROXY.items():
            b = gw.bodies(got.get(f"{tag}/{case}"))
            b = sorted(b) if case == "stderr" else b
            check(b == stored, f"{'2' if case in ('stderr', 'short-time') else '3' if case == 'recorded-split' else '1'}. {tag} {case}: {len(stored)} rows as expected ({show(b)})")
    recs = got.get("edge/recorded") or []
    check(len(recs) == len(RECORDED) == 24, f"3. the {len(RECORDED)} recorded lines are one row each ({len(recs)})")
    for line, (_, lr) in zip(RECORDED, recs):
        sent, body = json.loads(line), lr["body"].get("stringValue", "")
        try:
            stored = json.loads(body)
        except ValueError:
            stored = {}
        bare = lambda d: {k: v for k, v in d.items() if k not in MASKED}
        check(bare(stored) == bare(sent) and list(stored) == list(sent) and lr.get("severityText") == sent["level"].upper(), f"3. recorded, {sent['scope']}, {sent['time'][-9:]}: level and fields as written ({body[:160] if bare(stored) != bare(sent) else 'ok'})")
    for case, (lines, stored) in JSON_ONLY.items():
        recs = got.get(f"kagent/{case}") or []
        b = gw.bodies(recs)
        if case in ("long-150", "long-300"):
            n = 1 if case == "long-150" else 2
            check(len(b) == 1 + n and lines[0].startswith(b[0]) and len(b[0]) == PART and b[1:] == [GONE] * n, f"4. {case}: the first part as written, {n} later part(s) without text ({show(b)})")
        elif case.startswith("long-"):
            check(b == [lines[0][:PART] + "\n" + CUT], f"4. {case}: the later part is joined to the first and not stored ({show(b)})")
        else:
            check(b == stored, f"{'5' if case == 'levels' else '4'}. {case}: stored as expected ({show(b)})")
        gone = [x for x in recs if x[1]["body"].get("stringValue", "").startswith(GONE)]
        check(all(so.bare(res, lr, {"log.iostream", "log.file.path", so.MARK}) and lr["attributes"][so.MARK] == "not a JSON line" for res, lr in gone), f"4. {case}: the {len(gone)} rows without text have no severity and the mark")
    sev = [lr.get("severityText") for _, lr in got.get("kagent/levels") or []]
    check(sev == ["DEBUG", "INFO", "WARN", "ERROR"], f"5. the ordinary lines keep their level ({sev})")
    mine = [f"{P}-{x}" for x in ("five", "hundred", "thousand", "big", "before", "after", "short", "milli", "json", "SID")]
    check(not [x for x in mine if x in raw], "1/2. nothing planted in the proxy's further lines is in what the collector wrote")
    check(P not in "".join(b for c in JSON_ONLY for b in gw.bodies(got.get(f"kagent/{c}"))), "4. nothing planted in the container of the list is stored")

    print("--- controls")
    plain = lambda g, cont: {c: gw.bodies(g.get(f"{cont}/{c}")) for c in JSON_ONLY}
    got0, _, _ = run(image, relay, without(tr, (0, 1)))
    check(plain(got, "app") == plain(got0, "app") and all(plain(got, "app").values()) and P in str(plain(got, "app")["panic"]), "5. the same lines in another container are stored as without the rule")
    got1, _, _ = run(image, relay, without(tr, (0,)))
    k1 = plain(got1, "kagent")
    check(P in "".join(k1["long-150"]) and P in "".join(k1["panic"]) and P in "".join(k1["plain"]) and P not in "".join(k1["long-spaces"]), "6. CONTROL: without the first group the later part, the crash report and the plain line are stored")
    got2, _, _ = run(image, relay, without(tr, (1,)))
    k2 = plain(got2, "kagent")
    check(P in "".join(k2["long-spaces"]) and P in "".join(k2["long-brace"]) and P not in "".join(k2["plain"]), "6. CONTROL: without the second group a later part that was joined is stored")
    old = copy.deepcopy(relay)
    ops = [o for o in old["receivers"]["filelog"]["operators"] if o["id"] != "recombine-gateway"]
    for o in ops:
        if o["id"] == "recombine-multiline":
            del o["if"]
    old["receivers"]["filelog"]["operators"] = ops
    got3, _, _ = run(image, old, tr)
    n = len(got3.get("edge/breaks-1200") or [])
    check(n == 1202, f"6. CONTROL: without the join step the text with 1,200 breaks is a row for each line ({n})")

    print("--- the list")

    def helm(value):
        return subprocess.run(["helm", "template", "t", str(root / "charts/otel-collector-daemonset"), "-n", "krateo-system", "--set-json", f"{KEY}={value}"], capture_output=True, text=True)

    for what, value in (("a name that is not a container's", '["Bad_Name"]'), ("a pattern", '["a|.*"]'), ("the proxy's container", '["agentgateway"]'), ("null", "null"), ("a text", '"kagent"')):
        r = helm(value)
        check(r.returncode != 0 and "jsonOnlyContainers" in r.stderr, f"7. {what}: refused ({r.stderr.strip()[-160:]!r})")
    off, two = helm("[]"), helm('["kagent","helper"]')
    check(off.returncode == 0 and GONE not in off.stdout, "7. an empty list: rendered without the rule")
    check(two.returncode == 0 and "^(?:kagent|helper)$" in two.stdout, "7. two names: both are in the rule")
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
