#!/usr/bin/env python3
"""The rule that matters after two sealers ran (seal-race-docker.sh): the table and the sealers' own lines agree.

usage: seal-race-rules.py SEALS.tsv OUT...      SEALS.tsv: seal_seq<TAB>seal_hash<TAB>toString(window_end), one line per row of the seal table
       (the sealers' stdout files follow). Prints one line: `ok race`, `ok late` or `BAD <why>`.

  - no seal number twice;
  - every seal has exactly ONE "audit seal written" event with its number and its hash, and no event names a seal that is not there;
  - the window_end each sealer printed ("sealed seq=N ... window_end=W") is the table's, character for character (the comparison the read-back makes);
  - `race` when a sealer said seal_race, `late` when none did (the second sealer started after the first had finished, read a newer seal and wrote the next number).
"""
import json
import re
import sys
from collections import Counter

seals = {}
dup = []
for line in open(sys.argv[1]).read().splitlines():
    seq, h, we = line.split("\t")
    if seq in seals:
        dup.append(seq)
    seals[seq] = (h, we)
events, printed, races = Counter(), {}, 0
for path in sys.argv[2:]:
    for line in open(path, errors="replace").read().splitlines():
        m = re.match(r"sealed seq=(\d+) rows=\d+ window_end=(.*)$", line)
        if m:
            printed[m.group(1)] = m.group(2).strip()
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
why = []
if dup:
    why.append(f"number twice: {dup}")
for seq, (h, we) in sorted(seals.items(), key=lambda kv: int(kv[0])):
    n = events.get((seq, h), 0)
    if n != 1:
        why.append(f"seal {seq} has {n} seal events")
    if seq in printed and printed[seq] != we:
        why.append(f"seal {seq}: sealer printed window_end {printed[seq]!r}, table says {we!r}")
for (seq, h), n in events.items():
    if seq not in seals or seals[seq][0] != h:
        why.append(f"event for seal {seq} {str(h)[:8]} with no such seal")
print("BAD " + "; ".join(why) if why else ("ok race" if races else "ok late"))
