#!/usr/bin/env python3
"""The addresses named by a request's headers have a field of their own in the audit records, krateo.request.claimed_addresses (otel-collector-daemonset 0.1.77):
the rendered statements that shorten it, without docker. What they do to an address is in tests/address-shortening-docker.py and tests/address-equality-docker.py.

Checks, in every config the chart renders that has an audit pipeline (the node agent, child mode, the audit collector with its queue in memory and on disk):
  1. the condition of the processor names the field, so a record that holds nothing else is not skipped;
  2. the statements of the field are those of krateo.request.source_ips with other names, one for one, plus the one that turns anything but a list into a placeholder,
     which runs first;
  3. the names the two lists use in `cache` are apart; the only one both read is `exact`;
  4. the field is deleted before the new list is written, unconditionally for a record that is not exact;
  5. both audit pipelines run the processor last; the field is deleted from a record that is not an audit record;
  6. audit.enabled false: no statement shortens the field (the switch is one for all the fields), and the deletion from other records stays.
CONTROLS: a statement less, a changed one and a shared name in `cache` are each found.

Run: python3 tests/claimed-addresses-render.py [repo-root]    Needs helm, PyYAML."""
import copy
import pathlib
import re
import subprocess
import sys

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
FIELD, FIRST, PROC = "krateo.request.claimed_addresses", "krateo.request.source_ips", "transform/address-minimise-audit"
GUARD = f'set(attributes["{FIELD}"], Split("::/0", ",")) where cache["exact"] == nil and attributes["{FIELD}"] != nil and not IsList(attributes["{FIELD}"])'
DELETE = r'delete_matching_keys(attributes, "^krateo\\.request\\.claimed_addresses$")'
SWITCH = "opentelemetry-collector.config.addressMinimisation.audit.enabled=false"
SHAPES = {"node agent": [], "audit collector": ["--set", "auditCollector.enabled=true"],
          "audit collector, queue on disk": ["--set", "auditCollector.enabled=true", "--set", "auditCollector.queue.disk.enabled=true"],
          "child mode": ["-f", str(ROOT / "tests/fixtures/collector-child-values.yaml")]}
failures = []


def check(ok, msg):
    print(("ok    " if ok else "FAIL  ") + msg, flush=True)
    if not ok:
        failures.append(msg)


def relays(args):
    r = subprocess.run(["helm", "template", "t", str(ROOT / "charts/otel-collector-daemonset"), "-n", "krateo-system", *args], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit("helm template failed: " + r.stderr[-400:])
    docs = [d for d in yaml.safe_load_all(r.stdout) if d and d["kind"] == "ConfigMap" and "relay" in d.get("data", {})]
    return {d["metadata"]["name"]: ottl_text.load(d["data"]["relay"]) for d in docs}


def names(stmts):
    return {n for s in stmts for n in re.findall(r'cache\["([^"]+)"\]', s)}


def parts(stmts):
    """(statements of source_ips, statements of the new field): a statement belongs to a field when it names it or a cache name that only this field's statements set."""
    own = {}
    for field in (FIRST, FIELD):
        # the first statement that names the field, up to the one that writes the new list
        at = [i for i, s in enumerate(stmts) if f'attributes["{field}"]' in s or f'"{field}")' in s]
        own[field] = stmts[at[0]:at[-1] + 1] if at else []
    return own[FIRST], own[FIELD]


def renamed(stmts):
    s = [x.replace(FIRST, FIELD) for x in stmts]
    s = [re.sub(r'cache\["s([0-7l][to]|last)"\]', r'cache["c\1"]', x) for x in s]
    return [x.replace('cache["nips"]', 'cache["nclaimed"]') for x in s]


def faults(relay):
    """What is wrong with the processor of one config, as texts; empty = right."""
    groups = relay["processors"][PROC]["log_statements"]
    out = []
    if len(groups) != 1:
        return [f"{len(groups)} groups"]
    if f'attributes["{FIELD}"] != nil' not in " ".join(groups[0]["conditions"]).split(" or "):
        out.append("the condition does not name the field")
    first, second = parts(groups[0]["statements"])
    if len(first) < 200:
        out.append(f"{len(first)} statements for source_ips")
    if not second or second[0] != GUARD:
        out.append("the first statement is not the one for a value that is no list")
    if second[1:] != renamed(first):
        out.append("the statements are not those of source_ips under other names")
    if names(first) & names(second) != {"exact"}:
        out.append(f"both lists use {sorted(names(first) & names(second))}")
    tail = [f'delete_key(attributes, "{FIELD}") where cache["exact"] == nil and attributes["{FIELD}"] != nil',
            f'set(attributes["{FIELD}"], cache["nclaimed"]) where cache["exact"] == nil and cache["nclaimed"] != nil']
    if second[-2:] != tail:
        out.append("the field is not deleted right before the new list is written")
    return out


seen = 0
for shape, args in SHAPES.items():
    for name, relay in sorted(relays(args).items()):
        pipes = {n: p["processors"] for n, p in relay["service"]["pipelines"].items() if n in ("logs/audit", "logs/gateway-audit")}
        if not pipes:
            continue
        seen += 1
        bad = faults(relay)
        check(not bad, f"{shape}, {name}: the field is shortened by the statements of source_ips, apart from them ({bad})")
        check(all(p[-1] == PROC for p in pipes.values()), f"{shape}, {name}: the processor is the last one of {sorted(pipes)}")
        blocks = [b for b in relay["processors"]["transform"]["log_statements"] if DELETE in b["statements"]]
        check(len(blocks) == 1 and blocks[0]["conditions"] == ['attributes["event.name"] != "audit"'], f"{shape}, {name}: a record that is not an audit record loses the field")
check(seen >= 5, f"{seen} configs with an audit pipeline were read")

off = next(r for r in relays(["--set", SWITCH]).values())
check(PROC not in off["processors"] and DELETE in str([b["statements"] for b in off["processors"]["transform"]["log_statements"]]).replace("\\\\", "\\"),
      "audit.enabled false: no processor for the audit fields, and the deletion from other records stays")

right = next(r for r in relays([]).values())
stmts = right["processors"][PROC]["log_statements"][0]["statements"]
at = next(i for i, s in enumerate(stmts) if s.startswith('append(cache["nclaimed"]'))
for what, change in (("one statement less", lambda s: s.pop(at)), ("an entry appended as it came", lambda s: s.__setitem__(at, s[at].replace('cache["c0o"]', f'attributes["{FIELD}"][0]'))),
                     ("a name in `cache` that source_ips uses", lambda s: s.__setitem__(slice(None), [x.replace('cache["c0o"]', 'cache["s0o"]') for x in s])),
                     ("no statement for a text", lambda s: s.remove(GUARD))):
    broken = copy.deepcopy(right)
    change(broken["processors"][PROC]["log_statements"][0]["statements"])
    check(bool(faults(broken)), f"CONTROL: {what} is found ({faults(broken)})")
broken = copy.deepcopy(right)
broken["processors"][PROC]["log_statements"][0]["conditions"] = [broken["processors"][PROC]["log_statements"][0]["conditions"][0].replace(f' or attributes["{FIELD}"] != nil', "")]
check(bool(faults(broken)), f"CONTROL: a condition that does not name the field is found ({faults(broken)})")
print(f"{len(failures)} failed")
sys.exit(1 if failures else 0)
