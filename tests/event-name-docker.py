#!/usr/bin/env python3
"""A record's event name is copied to the attribute event.name when the record has one and the attribute is not there (otel-collector-daemonset 0.1.73).

The chart is rendered and its processor transform/event-name runs as rendered in the pinned collector image, over ordinary made-up rows.
  1. a row without an event name has no event.name at all, not an empty one;
  2. a row with an event name and without the attribute gets it;
  3. a row whose event.name differs from its event name keeps it, and so does one that has the attribute only;
  4. CONTROL: with the two conditions as two entries, which are alternatives, 1 has an empty event.name and the first row of 3 is overwritten.
Run: python3 tests/event-name-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import importlib.util
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit)
from free_ports import free_port  # noqa: E402

spec = importlib.util.spec_from_file_location("gwwarn", HERE / "gateway-proxy-warning-docker.py")
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)  # the rendered chart and the collector in a container

NAME = "transform/event-name"
KEY = "event.name"
# case -> (the record's event name, the attribute as sent, the attribute stored); None = not there
CASES = {"plain": (None, None, None), "named": ("page.shown", None, "page.shown"), "differs": ("page.shown", "list.opened", "list.opened"), "attribute-only": (None, "list.opened", "list.opened")}
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def run(image, processor):
    """-> ({case: the stored attribute event.name, None when it is not there}, the collector's log)"""
    port = free_port()
    c = gw.Collector(image, {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {NAME: processor}, "exporters": {"file": {"path": "/out/rows.jsonl", "flush_interval": "200ms"}},
                             "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": [NAME], "exporters": ["file"]}}}}, (port, 4318))
    try:
        for case, (event, attribute, _) in CASES.items():
            row = {"timeUnixNano": str(time.time_ns()), "body": {"stringValue": case}, "attributes": [gw.kv("t", case)] + ([gw.kv(KEY, attribute)] if attribute else [])}
            gw.post(port, [{**row, **({"eventName": event} if event else {})}], {"service.name": "made-up"})
        got = {}
        for _ in range(60):
            got = {lr["attributes"]["t"]: lr["attributes"].get(KEY) for _, lr in gw.records(c.work / "out" / "rows.jsonl")}
            if len(got) == len(CASES):
                break
            time.sleep(0.5)
        return got, c.log()
    finally:
        c.close()


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    relay, image = gw.daemonset(root)
    users = sorted(n for n, p in relay["service"]["pipelines"].items() if NAME in (p.get("processors") or []))
    check(bool(users), f"the chart uses the processor ({users})")
    got, log = run(image, copy.deepcopy(relay["processors"][NAME]))
    check(set(got) == set(CASES) and "\terror\t" not in log, f"every row arrived, no error in the collector's log ({sorted(got)})")
    for case, part in (("plain", 1), ("named", 2), ("differs", 3), ("attribute-only", 3)):
        check(case in got and got[case] == CASES[case][2], f"{part}. {case}: event.name is {got.get(case, 'no row')!r}, expected {CASES[case][2]!r}")
    two = copy.deepcopy(relay["processors"][NAME])
    group = two["log_statements"][0]
    check(len(two["log_statements"]) == 1 and len(group["conditions"]) == 1 and len(group["conditions"][0].split(" and ")) == 2, f"one group with one condition of two parts ({group['conditions']})")
    group["conditions"] = group["conditions"][0].split(" and ")
    got, _ = run(image, two)
    check(got.get("plain") == "" and got.get("differs") == "page.shown", f"4. CONTROL: with two entries an empty event.name is stored and the sent one is overwritten ({got})")
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
