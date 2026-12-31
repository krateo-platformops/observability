#!/usr/bin/env python3
"""Writes days of the audit export, in the layout the export Job writes, from a made-up chain, with no ClickHouse and no store.

tests/export-auditor.sh checks tests' copy of audit-verify-day.sh against these directories, good and tampered, and
tests/export-flow.py compares them with what the Job really wrote. The rules here are the contract in the README ("The export"):

  * a day is the seals whose window_start is in [00:00, 24:00) UTC; the seals before the day of seal 1's window_end count in that day
  * every day from the first to the last closed one has a manifest; a day no window starts in is kind=no_window
  * a rows part holds whole seals, sorted by (seal_seq, row_hash); gzip -n; manifest.json last

Two forms of a seal: SECOND_FROM=N makes seal N and all after it seals of the second form (default 0: none). SECOND_BAD=NAME:N changes seal N for a test: first_again (it is of the
first form), no_digest (it names no digest), digest_again (it names one), newest_off (it names another time).

    gen-day.py OUTDIR            writes the default chain below to OUTDIR/<YYYY-MM-DD>/
"""
import datetime
import gzip
import hashlib
import io
import json
import os
import sys

NS = 1_000_000_000
DAY_NS = 86400 * NS
GENESIS = hashlib.sha256(b"krateo-audit-genesis").hexdigest()


def sha(b):
    return hashlib.sha256(b).hexdigest()


def day_of(ns):
    return datetime.datetime.fromtimestamp(ns // NS, datetime.timezone.utc).date()


def day_start_ns(d):
    return int(datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc).timestamp()) * NS


SALT = os.environ.get("CHAIN_SALT", "")


def preimage_for(n):
    nasty = ["tab\there", "new\nline", 'quote " and back\\slash', "unicode \u00e9\u4e2d\U0001f600", "trailing newline\n", "", "nul\x00inside"]
    head = f"2026-12-01 00:00:{n % 60:02d}.000000000|t{n}|s{n}|INFO|svc{SALT}|".encode()
    if n % 8 == 0:
        return head + b"bytes that are not UTF-8: \xff\xfe|{}|{}"
    return head + f"{nasty[n % len(nasty)]}|{{'a':'1'}}|{{}}".encode()


def make_chain(ends, rows_per_window):
    """ends: window_end in ns, ascending. rows_per_window: row count of each window. Returns the seals with their rows."""
    second = int(os.environ.get("SECOND_FROM", "0"))
    bad, _, bad_seq = os.environ.get("SECOND_BAD", "").partition(":")
    bad = {bad: int(bad_seq)} if bad else {}
    seals, figures, prev_hash, prev_end, n = [], [], GENESIS, 0, 0
    for seq, (end, count) in enumerate(zip(ends, rows_per_window), 1):
        rows = []
        for _ in range(count):
            n += 1
            pre = preimage_for(n)
            rows.append((sha(pre), pre))
        rows.sort(key=lambda r: r[0])
        segment = sha("".join(r[0] for r in rows).encode())
        newest = end - 5 * NS if rows else 0
        more = {}
        if second and seq >= second and bad.get("first_again") != seq:
            digest = sha("\n".join(figures).encode()) if (seq == second and seq > 1 and bad.get("no_digest") != seq) or bad.get("digest_again") == seq else ""
            named = newest + 1 if bad.get("newest_off") == seq else newest
            more = dict(form=2, newest_ns=named, period_days=739, earlier_digest=digest)
            seal = sha(f"krateo-audit-seal/2|{seq}|{prev_end}|{end}|{count}|{named}|739|{segment}|{prev_hash}|{digest}".encode())
        else:
            seal = sha((segment + prev_hash).encode())
        figures.append(f"{seq}|{prev_end}|{end}|{count}|{newest}")
        seals.append(dict(seal_seq=seq, window_start_ns=prev_end, window_end_ns=end, row_count=count, segment_hash=segment,
                          prev_seal_hash=prev_hash, seal_hash=seal, sealed_at_ns=end + NS, rows=rows, **more))
        prev_hash, prev_end = seal, end
    return seals


def row_line(seq, rh, pre):
    try:
        text = pre.decode("utf-8")
        body = '"preimage":' + json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    except UnicodeDecodeError:
        import base64
        body = '"preimage_b64":"' + base64.b64encode(pre).decode() + '"'
    return f'{{"seal_seq":{seq},"row_hash":"{rh}",{body}}}\n'.encode()


def gz(data):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=6) as f:
        f.write(data)
    return buf.getvalue()


def write_days(out, seals, part_rows=1000):
    """Every closed day from the first one. Returns the list of day names written."""
    first_end = seals[0]["window_end_ns"]
    first_day = day_of(first_end)
    head_end = seals[-1]["window_end_ns"]
    names, prev = [], None
    d = first_day
    while day_start_ns(d) + DAY_NS <= head_end:
        s, e = day_start_ns(d), day_start_ns(d) + DAY_NS
        mine = [x for x in seals if (x["window_start_ns"] < e if d == first_day else s <= x["window_start_ns"] < e)]
        dd = os.path.join(out, d.isoformat())
        os.makedirs(dd, exist_ok=True)
        files, manifest = [], dict(schema="krateo-audit-export/v1", day=d.isoformat(), day_start_ns=str(s), day_end_ns=str(e), covers_until_ns=str(e))
        if mine:
            lines = "".join(json.dumps({k: (str(v) if k.endswith("_ns") else v) for k, v in x.items() if k != "rows"}, separators=(",", ":")) + "\n" for x in mine)
            blob = lines.encode()
            open(os.path.join(dd, "seals.jsonl"), "wb").write(blob)
            files.append(dict(name="seals.jsonl", bytes=len(blob), sha256=sha(blob)))
            parts, cur, cur_rows, first_seq, last_seq = [], bytearray(), 0, None, None
            def flush():
                nonlocal cur, cur_rows, first_seq, last_seq
                if first_seq is None:
                    return
                blob = gz(bytes(cur))
                name = f"rows-{len(parts) + 1:04d}.jsonl.gz"
                open(os.path.join(dd, name), "wb").write(blob)
                parts.append(dict(name=name, bytes=len(blob), sha256=sha(blob), rows=cur_rows, first_seal_seq=first_seq, last_seal_seq=last_seq))
                cur, cur_rows, first_seq, last_seq = bytearray(), 0, None, None
            for x in mine:
                if cur_rows and cur_rows + len(x["rows"]) > part_rows:
                    flush()
                for rh, pre in x["rows"]:
                    cur += row_line(x["seal_seq"], rh, pre)
                cur_rows += len(x["rows"])
                if x["rows"]:
                    first_seq = x["seal_seq"] if first_seq is None else first_seq
                    last_seq = x["seal_seq"]
            flush()
            files += parts
            last_end = max(x["window_end_ns"] for x in mine)
            manifest["covers_until_ns"] = str(max(e, -(-last_end // DAY_NS) * DAY_NS))
            evs = [x["window_end_ns"] - 5 * NS for x in mine if x["rows"]]
            manifest.update(event_time_min_ns=str(min(evs)) if evs else None, event_time_max_ns=str(max(evs)) if evs else None)
            manifest.update(kind="windows", first_day=(d == first_day and mine[0]["seal_seq"] == 1), seal_count=len(mine),
                            first_seal_seq=mine[0]["seal_seq"], last_seal_seq=mine[-1]["seal_seq"], chain_in=mine[0]["prev_seal_hash"],
                            chain_out=mine[-1]["seal_hash"], row_count=sum(x["row_count"] for x in mine), covered_by_seal_seq=None)
        else:
            cover = [x for x in seals if x["window_start_ns"] < s][-1]
            manifest.update(event_time_min_ns=None, event_time_max_ns=None)
            manifest.update(kind="no_window", first_day=False, seal_count=0, first_seal_seq=None, last_seal_seq=None, chain_in=cover["seal_hash"],
                            chain_out=cover["seal_hash"], row_count=0, covered_by_seal_seq=cover["seal_seq"])
        manifest["previous_day"] = prev
        manifest["files"] = files
        text = (json.dumps(manifest, indent=1) + "\n").encode()
        open(os.path.join(dd, "manifest.json"), "wb").write(text)
        prev = dict(day=d.isoformat(), chain_out=manifest["chain_out"], manifest_sha256=sha(text), covers_until_ns=manifest["covers_until_ns"])
        names.append(d.isoformat())
        d += datetime.timedelta(days=1)
    return names


def default_chain():
    """Seven days around the cases that matter, from 2026-12-01 (the first day, with seal 1):
    Dec 1: windows with 3, 0 and 2 rows, and the one that starts at 20:00 and ends in Dec 2.
    Dec 2: windows with unicode, tab and newline rows, one of them empty.
    Dec 3: windows and no rows at all (an empty day, not a missing one); its last window spans all of Dec 4.
    Dec 4: no window starts in it (kind no_window).
    Dec 5: a window that ends exactly at midnight. The head ends in Dec 6, so Dec 1 to Dec 5 are closed."""
    base = day_start_ns(datetime.date(2026, 12, 1))
    h = 3600 * NS
    d = DAY_NS
    ends = [base + 6 * h, base + 12 * h, base + 20 * h, base + d + 6 * h, base + d + 12 * h, base + d + 22 * h,
            base + 2 * d + 3 * h, base + 2 * d + 12 * h, base + 4 * d + 23 * h, base + 5 * d, base + 5 * d + 3 * h]
    rows = [3, 0, 2, 4, 0, 7, 0, 0, 0, 1, 2]
    return make_chain(ends, rows)


if __name__ == "__main__":
    out = sys.argv[1]
    names = write_days(out, default_chain(), part_rows=int(os.environ.get("PART_ROWS", "6")))
    print("\n".join(names))
