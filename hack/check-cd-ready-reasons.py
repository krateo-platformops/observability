#!/usr/bin/env python3
"""Gate: the (status, reason) pairs sre-krateo-definition-not-ready does NOT fire on are the table's.

core-provider writes a failed Ready on a CompositionDefinition as a successful reconcile that only
sets status.conditions[type=Ready]. Its table, docs/cd-ready-reasons.json, gives every Ready
(status, reason) pair a verdict: healthy, converging, unevaluated or failed. The alert fires on a
Ready whose status is not True and whose (status, reason) is NOT IN a list of pairs, so:

  - the list is the pairs of every Ready row whose verdict is converging or unevaluated;
  - every healthy row has status True (the alert never fires on True), except a (status, reason) the
    pause witness names: the alert's where holds the token %NOT_PAUSED%, which
    charts/krateo-observability/templates/default-alerts.yaml expands to one NOT arrayExists term over
    exactly the triples (type, status, reason) it lists. A healthy Ready row with a status that is not
    True is accepted only when the token is in the where AND its (status, reason) is a Ready triple of
    that expansion (2.13.164: Unknown/ReconcilePaused, written on a paused definition with a spec change
    pending). The triples are parsed from the template, the single source of truth; a template whose
    witness cannot be parsed fails. Such a pair must not be on the NOT IN list (the witness silences it,
    not the list). Any other healthy row that is not True fails: the alert would fire on it;
  - every failed row has a status that is not True (or the alert would be silent on it);
  - the where holds the `status != 'True'` clause.

It holds the message and key names sre-krateo-composition-reconcile-error reads to core-provider's log-line
contract (docs/internals/engine-log-lines.md at the same tag). That alert leaves out the
CompositionDefinition controller's "Reconciler error" lines whose reconcileID is on a `definition refused`
line with verdict `failed`; a renamed msg or key in the contract, or a typo here, would silently leave the
duplicate in, so the msg, every key the subquery reads and the verdict literal must be in the contract.

It also holds defaultAlerts.definitionConvergenceBounds, the bounds of sre-krateo-definition-converging-too-long,
to the table: every Ready reason whose verdict is converging, or whose clearance kind is `next pass`,
has a bound with the table's status, and a bound names no other reason. A new converging or next-pass
reason with no bound fails here.

The table is open, a release can add a row, so this gate holds all of it to the table at the tag
pinned in hack/core-provider-pin.yaml. It fails closed: a table that cannot be fetched or parsed,
fewer Ready rows than MIN_READY_ROWS, a verdict it does not know, a (status, reason) pair that is both
failed and not, or a list it cannot find, all exit 1.

Run: python3 hack/check-cd-ready-reasons.py [--root DIR] [--table FILE | --url URL] [--values FILE]
  --table FILE  read the table from a file (the self-test, tests/check-cd-ready-reasons.py)
  --url URL     fetch from URL instead of the pinned tag's
  --contract FILE  read the log-line contract from a file (the self-test)
"""
import argparse
import json
import pathlib
import re
import sys
import time
import urllib.request

import yaml

ALERT = "sre-krateo-definition-not-ready"
RECONCILE = "sre-krateo-composition-reconcile-error"
PIN = "hack/core-provider-pin.yaml"
VALUES = "charts/krateo-observability/values.yaml"
TEMPLATE = "charts/krateo-observability/templates/default-alerts.yaml"
TOKEN = "%NOT_PAUSED%"
URL = "https://raw.githubusercontent.com/krateo-platformops/core-provider/{tag}/docs/cd-ready-reasons.json"
# 2026-11-28: core-provider 2.13.136 has 12 Ready rows. A table with fewer has lost rows, or this
# read the wrong thing, and a comparison over nothing passes.
MIN_READY_ROWS = 12
CONTRACT_URL = "https://raw.githubusercontent.com/krateo-platformops/core-provider/{tag}/docs/internals/engine-log-lines.md"
KNOWN = {"healthy", "converging", "unevaluated", "failed"}


def fetch(url):
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return r.read().decode()
        except Exception as e:  # any failure is a failure of the gate, not a pass
            last = e
            time.sleep(2 * attempt)
    raise SystemExit(f"FAIL cannot fetch {url}: {last}")


def witness_ready_pairs(root):
    """{(status, reason)} of the Ready triples in the %NOT_PAUSED% expansion of the template. Fails
    closed when the expansion cannot be found or holds no Ready triple."""
    text = (root / TEMPLATE).read_text()
    m = re.search(r'\$notPaused\s*:=\s*"(NOT arrayExists\(c -> .*?)"\s*\}\}', text)
    if not m:
        raise SystemExit(f"FAIL cannot find the $notPaused witness in {TEMPLATE}: cannot tell which healthy non-True pairs it silences")
    if not re.search(rf"replace\s+\"{TOKEN}\"\s+\$notPaused", text):
        raise SystemExit(f"FAIL {TEMPLATE} does not replace {TOKEN} with $notPaused")
    triples = re.findall(r"JSONExtractString\(c, 'type'\) = '(\w+)' AND JSONExtractString\(c, 'status'\) = '(\w+)' AND JSONExtractString\(c, 'reason'\) = '(\w+)'", m.group(1))
    if not triples:
        raise SystemExit(f"FAIL the witness in {TEMPLATE} holds no (type, status, reason) triple")
    return {(st, rs) for t, st, rs in triples if t == "Ready"}


def table_reasons(text, silenced=frozenset()):
    """(pairs the alert lists, failed pairs, Ready rows examined, healthy pairs that are not True and
    are silenced) of a table's text. A pair is (status, reason). `silenced` is the Ready pairs the pause
    witness silences, usable only when the where holds the token. Raises when a healthy row is not True
    and not silenced, or a failed row is True."""
    try:
        rows = json.loads(text)["reasons"]
    except Exception as e:
        raise SystemExit(f"FAIL the table is not JSON with a `reasons` list: {e}")
    ready = [r for r in rows if r.get("condition") == "Ready"]
    if len(ready) < MIN_READY_ROWS:
        raise SystemExit(f"FAIL {len(ready)} Ready rows examined, fewer than {MIN_READY_ROWS} (2026-11-28)")
    listed, failed, paused = set(), set(), set()
    for r in ready:
        v, pair = r.get("verdict"), (r.get("status"), r.get("reason"))
        if v not in KNOWN:
            raise SystemExit(f"FAIL Ready pair {pair} has verdict {v!r}, not one of {sorted(KNOWN)}: "
                             "decide what the alert does with it, then teach this gate")
        if v == "healthy" and pair[0] != "True" and pair in silenced:
            paused.add(pair)
        elif v == "healthy" and pair[0] != "True":
            raise SystemExit(f"FAIL healthy Ready pair {pair} has a status that is not True: the alert would fire on it")
        if v == "failed" and pair[0] == "True":
            raise SystemExit(f"FAIL failed Ready pair {pair} has status True: the alert never fires on a True")
        if v in ("converging", "unevaluated"):
            listed.add(pair)
        elif v == "failed":
            failed.add(pair)
    both = listed & failed
    if both:
        raise SystemExit(f"FAIL pair(s) {sorted(both)} are failed in one Ready row and not in another")
    return listed, failed, len(ready), paused


def needs_bound(text):
    """{reason: status} of every Ready row that must pass on its own: converging, or `next pass`."""
    out = {}
    for r in json.loads(text)["reasons"]:
        if r.get("condition") != "Ready":
            continue
        kind = (r.get("clearance") or {}).get("kind")
        if kind is None:
            raise SystemExit(f"FAIL Ready reason {r.get('reason')!r} has no clearance.kind")
        if r["verdict"] == "converging" or kind == "next pass":
            out[r["reason"]] = r["status"]
    return out


def bounds(root, values=None):
    b = yaml.safe_load((pathlib.Path(values) if values else root / VALUES).read_text())["defaultAlerts"].get("definitionConvergenceBounds")
    if not b:
        raise SystemExit("FAIL no defaultAlerts.definitionConvergenceBounds")
    return {k: v["status"] for k, v in b.items()}


def alert_where(root, values=None):
    values = yaml.safe_load((pathlib.Path(values) if values else root / VALUES).read_text())
    alerts = [a for a in values["defaultAlerts"]["alerts"] if a["name"] == ALERT]
    if len(alerts) != 1:
        raise SystemExit(f"FAIL {len(alerts)} alerts named {ALERT} in {VALUES}")
    return alerts[0]["where"]


def alert_list(root, values=None):
    where = alert_where(root, values)
    if "JSONExtractString(c, 'status') != 'True'" not in where:
        raise SystemExit(f"FAIL the where of {ALERT} has no `JSONExtractString(c, 'status') != 'True'`: it would fire on a healthy Ready")
    found = re.findall(r"\(JSONExtractString\(c, 'status'\), JSONExtractString\(c, 'reason'\)\) NOT IN \(((?:\('[^']*', '[^']*'\)(?:, )?)+)\)", where)
    if len(found) != 1:
        raise SystemExit(f"FAIL {len(found)} `(status, reason) NOT IN ((...))` lists in the where of {ALERT}")
    items = re.findall(r"\('([^']*)', '([^']*)'\)", found[0])
    if len(items) != len(set(items)) or not items:
        raise SystemExit(f"FAIL the list {items} is empty or repeats a pair")
    return set(items)


def contract(text):
    """(msg, keys, verdict) of the `definition refused` table in the contract doc. Fails closed."""
    m = re.search(r"^\|\s*`msg`\s*\|\s*`([^`]+)`\s*\|", text, re.M)
    keys = set(re.findall(r"^\|\s*`(\w+)`\s*\|", text, re.M))
    v = re.search(r"^\|\s*`verdict`\s*\|\s*`([^`]+)`", text, re.M)
    need = {"reason", "verdict", "namespace", "name", "reconcileID", "generation"}
    if not m or not v or not need <= keys:
        raise SystemExit(f"FAIL the log-line contract has no `msg` row, `verdict` row, or lacks keys {sorted(need - keys)}: cannot read it")
    return m.group(1), keys, v.group(1)


def reconcile_refusal(root, values=None):
    """(msg literal, keys read in the subquery, verdict literal) of the refusal exclusion in the where
    of RECONCILE. Fails when the where has no such exclusion."""
    values = yaml.safe_load((pathlib.Path(values) if values else root / VALUES).read_text())
    alerts = [a for a in values["defaultAlerts"]["alerts"] if a["name"] == RECONCILE]
    if len(alerts) != 1:
        raise SystemExit(f"FAIL {len(alerts)} alerts named {RECONCILE} in {VALUES}")
    where = alerts[0]["where"]
    if "AND NOT (JSONExtractString(Body, 'controllerKind') = 'CompositionDefinition' AND " not in where:
        raise SystemExit(f"FAIL the where of {RECONCILE} has no `AND NOT (controllerKind = 'CompositionDefinition' AND ...)` exclusion: one failing definition would open two incidents")
    if where.count("IN (SELECT") != 1:
        raise SystemExit(f"FAIL the where of {RECONCILE} has {where.count('IN (SELECT')} refusal subqueries, want 1")
    outer, sub = where.split("IN (SELECT", 1)
    if "JSONExtractString(Body, 'reconcileID')" not in outer.split("controllerKind", 1)[1]:
        raise SystemExit(f"FAIL the exclusion of {RECONCILE} does not read reconcileID of the error line")
    msgs = re.findall(r"JSONExtractString\(Body, 'msg'\) = '([^']*)'", sub)
    verdicts = re.findall(r"JSONExtractString\(Body, 'verdict'\) = '([^']*)'", sub)
    if len(msgs) != 1 or len(verdicts) != 1:
        raise SystemExit(f"FAIL the refusal subquery of {RECONCILE} has {len(msgs)} msg and {len(verdicts)} verdict equality terms, want 1 each")
    return msgs[0], set(re.findall(r"JSONExtractString\(Body, '(\w+)'\)", sub)) - {"msg"}, verdicts[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(pathlib.Path(__file__).resolve().parent.parent))
    ap.add_argument("--table")
    ap.add_argument("--url")
    ap.add_argument("--contract")
    ap.add_argument("--values", help="read the alerts and bounds from this values file (the self-test)")
    a = ap.parse_args()
    root = pathlib.Path(a.root)
    m = re.search(r"^tag:\s*(\S+)\s*$", (root / PIN).read_text(), re.M)
    if not m:
        raise SystemExit(f"FAIL no `tag:` in {PIN}")
    tag = m.group(1)
    text = pathlib.Path(a.table).read_text() if a.table else fetch(a.url or URL.format(tag=tag))
    # The pause witness silences a healthy non-True pair only when the where holds the token.
    silenced = witness_ready_pairs(root) if TOKEN in alert_where(root, a.values) else frozenset()
    good, bad, n, paused = table_reasons(text, silenced)
    have = alert_list(root, a.values)
    print(f"core-provider {tag}: {n} Ready rows, {len(good)} converging or unevaluated pairs, {len(bad)} failed, {len(paused)} healthy and silenced by {TOKEN}; alert lists {len(have)}")
    if have & paused:
        print(f"FAIL healthy pair(s) {sorted(have & paused)} are on the NOT IN list: the pause witness silences them, the list must not")
        sys.exit(1)
    missing, extra = sorted(good - have), sorted(have - good)
    if missing:
        print(f"FAIL converging or unevaluated in the table, missing from the alert's list (it would fire on them): {missing}")
    if extra:
        print(f"FAIL on the alert's list, not a converging or unevaluated Ready pair in the table (it would stay silent on them): {extra}")
    ctext = pathlib.Path(a.contract).read_text() if a.contract else fetch(CONTRACT_URL.format(tag=tag))
    c_msg, c_keys, c_verdict = contract(ctext)
    a_msg, a_keys, a_verdict = reconcile_refusal(root, a.values)
    print(f"{RECONCILE} reads msg {a_msg!r}, keys {sorted(a_keys)}, verdict {a_verdict!r}; the contract at {tag} has msg {c_msg!r}, {len(c_keys)} keys")
    c_bad = []
    if a_msg != c_msg:
        c_bad.append(f"msg {a_msg!r} is not the contract's {c_msg!r}")
    if sorted(a_keys - c_keys):
        c_bad.append(f"key(s) {sorted(a_keys - c_keys)} are not in the contract")
    if "reconcileID" not in a_keys:
        c_bad.append("the subquery does not read reconcileID")
    if a_verdict != c_verdict or a_verdict not in {r for r in KNOWN}:
        c_bad.append(f"verdict {a_verdict!r} is not the contract's {c_verdict!r}")
    # The alert counts every CD-controller error line without a refusal line, so it is right about the observe-only
    # reason only where the contract says that error logs the refusal line too (core-provider 2.13.153).
    if not re.search(r"observe-only\s+`CreateWithheldByPolicy`\s+error", ctext):
        c_bad.append("the contract does not say the observe-only `CreateWithheldByPolicy` error logs `definition refused`")
    for b_ in c_bad:
        print(f"FAIL {RECONCILE}: {b_} (the duplicate with {ALERT} would return)")
    need, have_b = needs_bound(text), bounds(root, a.values)
    print(f"{len(need)} converging or next-pass Ready reasons need a bound; {len(have_b)} have one")
    nob = sorted(set(need) - set(have_b))
    stale = sorted(set(have_b) - set(need))
    wrong = sorted(r for r in set(need) & set(have_b) if need[r] != have_b[r])
    if nob:
        print(f"FAIL converging or next-pass in the table, no bound in definitionConvergenceBounds (a definition could sit in them forever): {nob}")
    if stale:
        print(f"FAIL a bound for a reason that is not converging or next-pass in the table: {stale}")
    if wrong:
        print(f"FAIL a bound whose status is not the table's: {wrong}")
    if missing or extra or nob or stale or wrong or c_bad:
        sys.exit(1)
    print("ok   every converging and next-pass reason has a bound, with the table's status")
    print(f"ok   {RECONCILE}'s refusal exclusion reads the contract's msg, keys and verdict")
    print("ok   the alert's (status, reason) list is the table's converging and unevaluated Ready pairs; healthy rows are True, failed rows are not")


if __name__ == "__main__":
    main()
