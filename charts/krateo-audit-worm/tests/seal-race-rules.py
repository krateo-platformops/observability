#!/usr/bin/env python3
"""The rule that matters after two sealers ran (seal-race-docker.sh): the table and the sealers' own lines agree.

usage: seal-race-rules.py --self-test   or   seal-race-rules.py SEALS.tsv OUT...      SEALS.tsv: seal_seq<TAB>seal_hash<TAB>toString(window_end), one line per row of the seal table
       (the sealers' stdout files follow). Prints one line: `ok race`, `ok late` or `BAD <why>`.

  - no seal number twice;
  - every seal has exactly ONE "audit seal written" event with its number and its hash, and no event names a seal that is not there. The one exception: two sealers
    that read the SAME nanosecond as the end of the same window (seen in CI, 1 round of 30) build one and the same seal, the table holds it once and both say so.
    That is two identical statements, not a contradiction: allowed only when both printed the window_end the table has. Two different ends stay BAD;
  - the window_end each sealer printed ("sealed seq=N ... window_end=W") is the table's, character for character (the comparison the read-back makes);
  - `race` when a sealer said seal_race, `late` when none did (the second sealer started after the first had finished, read a newer seal and wrote the next number).
"""
import json
import re
import sys
from collections import Counter


def verdict(table, outs):
    """table: the text of SEALS.tsv; outs: the text of each sealer's stdout."""
    seals, dup = {}, []
    for line in table.splitlines():
        seq, h, we = line.split("\t")
        if seq in seals:
            dup.append(seq)
        seals[seq] = (h, we)
    events, printed, races = Counter(), {}, 0
    for text in outs:
        for line in text.splitlines():
            m = re.match(r"sealed seq=(\d+) rows=\d+ window_end=(.*)$", line)
            if m:
                printed.setdefault(m.group(1), []).append(m.group(2).strip())
            if not line.startswith("{"):
                continue
            try:
                a = json.loads(line)["attributes"]
            except Exception:
                continue
            if a.get("event.name") == "krateo.audit.seal":
                events[(a.get("krateo.audit.seal_seq"), a.get("krateo.audit.seal_hash"))] += 1
            if a.get("krateo.audit.status") == "seal_race":
                races += 1
    why, same_instant = [], False
    if dup:
        why.append(f"number twice: {dup}")
    for seq, (h, we) in sorted(seals.items(), key=lambda kv: int(kv[0])):
        n, said = events.get((seq, h), 0), printed.get(seq, [])
        if n == 2 and said == [we, we]:
            same_instant = True
        elif n != 1:
            why.append(f"seal {seq} has {n} seal events (window_end printed: {said}, table: {we!r})")
        for p in said:
            if p != we:
                why.append(f"seal {seq}: sealer printed window_end {p!r}, table says {we!r}")
    for (seq, h), n in events.items():
        if seq not in seals or seals[seq][0] != h:
            why.append(f"event for seal {seq} {str(h)[:8]} with no such seal")
    if why:
        return "BAD " + "; ".join(why)
    return "ok race" if races or same_instant else "ok late"


def has_reason(text):
    """A sealer that exits non-zero must say why in its own output: an ERROR line that carries a krateo.audit.status."""
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("severity_text") == "ERROR" and (o.get("attributes") or {}).get("krateo.audit.status"):
            return True
    return False


def self_test():
    def out(seq, h, we, status="ok", name="krateo.audit.seal"):
        ev = json.dumps({"attributes": {"event.name": name, "krateo.audit.status": status, "krateo.audit.seal_seq": seq, "krateo.audit.seal_hash": h}})
        return f"sealed seq={seq} rows=0 window_end={we}\n{ev}\n"
    lost = json.dumps({"attributes": {"event.name": "krateo.audit.integrity", "krateo.audit.status": "seal_race", "krateo.audit.seal_seq": "2"}}) + "\n"
    one, two = "1\th1\t00:01\n", "1\th1\t00:01\n2\th2\t00:02\n"
    first = out("1", "h1", "00:01")
    cases = [("one writes, the other says seal_race", two, [first, out("2", "h2", "00:02"), lost], "ok race"),
             ("the second starts later", two + "3\th3\t00:03\n", [first, out("2", "h2", "00:02"), out("3", "h3", "00:03")], "ok late"),
             ("both read the same nanosecond: one seal, said twice", two, [first, out("2", "h2", "00:02"), out("2", "h2", "00:02")], "ok race"),
             ("both claim it, with different window ends", two, [first, out("2", "h2", "00:02"), out("2", "h2", "00:09")], "BAD"),
             ("both claim it, both with an end the table does not have", two, [first, out("2", "h2", "00:09"), out("2", "h2", "00:09")], "BAD"),
             ("three claims of one seal", two, [first, out("2", "h2", "00:02") * 2, out("2", "h2", "00:02")], "BAD"),
             ("one number twice in the table", two + "2\th2\t00:02\n", [first, out("2", "h2", "00:02"), out("2", "h2", "00:02")], "BAD"),
             ("a seal nobody reported", two, [first, "", lost], "BAD"),
             ("a report of a seal that is not there", one, [first, out("2", "h2", "00:02"), ""], "BAD")]
    bad = [(n, want, got) for n, t, o, want in cases for got in [verdict(t, o)] if not got.startswith(want)]
    err = lambda st, sev: json.dumps({"severity_text": sev, "attributes": {"krateo.audit.status": st}}) + "\n"  # noqa: E731
    reasons = [("an ERROR line with a status", err("seal_not_unique", "ERROR"), True),
               ("a WARN line only", err("seal_race", "WARN"), False),
               ("an INFO line only", err("ok", "INFO"), False),
               ("no line at all", "", False),
               ("plain text only (a shell error)", "sh: cat: can't open '/work/ch.err.now'\n", False),
               ("an ERROR line without a status", json.dumps({"severity_text": "ERROR", "attributes": {}}) + "\n", False),
               ("a broken JSON line, then an ERROR line", "{not json\n" + err("store_unreachable", "ERROR"), True)]
    bad += [(n, want, has_reason(t)) for n, t, want in reasons if has_reason(t) != want]
    for b in bad:
        print("FAIL  rule self-test:", *b)
    print(f"rule self-test: {len(cases) + len(reasons) - len(bad)} of {len(cases) + len(reasons)}")
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    if sys.argv[1:2] == ["--reason"]:
        sys.exit(0 if has_reason(open(sys.argv[2], errors="replace").read()) else 1)
    print(verdict(open(sys.argv[1]).read(), [open(p, errors="replace").read() for p in sys.argv[2:]]))
