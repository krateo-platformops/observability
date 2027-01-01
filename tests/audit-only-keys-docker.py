#!/usr/bin/env python3
"""otel-collector-daemonset 0.1.75: the audit keys that name a person, or a person's account, are deleted from log records that are not audit records, through the
REAL collector. Audit records keep them, and so do the keys of other programs that end in `claim`.

The chart is rendered and its shared log processor `transform` runs as rendered, in a collector with an otlp receiver and a file exporter. Checks:
  1. a record without event.name, one with another event.name and one with an empty one lose every listed key, and keep every other attribute as it was sent;
  2. an audit record (event.name audit) with the same attributes comes out with all of them, as sent;
  3. MUTATION: with the statements taken out the keys are found on the plain record, so check 1 can fail.
tests/audit-rights-keys-render.py holds the same lists against the statement's pattern, without docker.

Run: python3 tests/audit-only-keys-docker.py [repo-root]
Needs docker and helm. Exit 0 = all passed.
"""
import copy
import importlib.util
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

spec = importlib.util.spec_from_file_location("addrshort", pathlib.Path(__file__).resolve().parent / "address-shortening-docker.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)
check, FAILS = A.check, A.FAILS

P = "krateo.audit."
DELETED = [P + k for k in ("affected_user.name", "affected_user.uid", "affected_user.claim", "identity.claim", "moved_to.claim", "reserved_for.claim",
                           "lookup.identity_claim", "acted_by.name", "membership.group", "membership.origin_ref.namespace", "membership.origin_ref.name",
                           "identity_provider.impersonator.id", "identity_provider.impersonator.name", "identity_provider.impersonator.realm", "identity_provider.groups_at_reading",
                           "identity_provider.group_id")] + ["krateo.request.claimed_addresses"]  # 0.1.77: shortened in the audit pipelines only, so it stays nowhere else
KEPT = [P + "lookup.names_found", P + "affected_user.no_claim", P + "other.claim", P + "outcome", P + "identity_provider.groups_at_reading_count", P + "identity_provider.resource_path", "group_id", "k8s.persistentvolumeclaim.name", "k8s.persistentvolumeclaim.claim",
        "volume.claim", "identity.claim", "oidc.claim", "lookup.identity_claim", "krateo.request.claimed_addresses_count", "xkrateo.request.claimed_addresses", "claimed_addresses"]
VALUES = {k: f"value-{i}" for i, k in enumerate(DELETED + KEPT)}
# (id, the event.name attribute or None)
PLAIN = [("none", None), ("other", "krateo.audit.integrity"), ("empty", ""), ("longer", "audit.extra")]


def request(tid, event):
    attrs = [A.attr("t", tid)] + ([] if event is None else [A.attr("event.name", event)]) + [A.attr(k, v) for k, v in VALUES.items()]
    return {"resourceLogs": [{"resource": {"attributes": [A.attr("service.name", "keys-test")]},
                              "scopeLogs": [{"scope": {"name": "example"}, "logRecords": [{"timeUnixNano": "1", "severityText": "INFO",
                                                                                            "body": {"stringValue": "a line"}, "attributes": attrs}]}]}]}


def config(relay, without_statement=False):
    proc = copy.deepcopy(relay["processors"]["transform"])
    proc.pop("trace_statements", None)
    proc.pop("metric_statements", None)
    taken = 0
    if without_statement:
        for g in proc["log_statements"]:
            keep = [s for s in g["statements"] if not s.startswith(('delete_matching_keys(attributes, "^krateo\\\\.audit\\\\.', 'delete_matching_keys(attributes, "^krateo\\\\.request\\\\.'))]
            taken += len(g["statements"]) - len(keep)
            g["statements"] = keep
        proc["log_statements"] = [g for g in proc["log_statements"] if g["statements"]]
        check(taken == 2, f"mutation: both statements are taken out ({taken})")
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": proc},
            "exporters": {"file": {"path": "/out/logs.jsonl", "flush_interval": "1s"}},
            "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["file"]}}}}


def attributes(row):
    return {x["key"]: x["value"].get("stringValue") for x in row[2].get("attributes", [])}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = A.render(root)
    requests = [request(t, e) for t, e in PLAIN] + [request("audit", "audit")]
    rows = A.run_collector(image, config(relay), requests)
    check(sorted(rows) == sorted([t for t, _ in PLAIN] + ["audit"]), f"every record came out ({sorted(rows)})")
    for tid, event in PLAIN:
        a = attributes(rows[tid])
        left = [k for k in DELETED if k in a]
        check(not left, f"event.name {event!r}: the {len(DELETED)} keys are gone (left: {left})")
        changed = [k for k in KEPT if a.get(k) != VALUES[k]]
        check(not changed, f"event.name {event!r}: the {len(KEPT)} other keys are as sent (not: {changed})")
    a = attributes(rows["audit"])
    changed = [k for k in VALUES if a.get(k) != VALUES[k]]
    check(not changed and len(a) == len(VALUES) + 2, f"the audit record has all {len(VALUES)} attributes as sent (not: {changed}; {len(a)} in all)")
    a = attributes(A.run_collector(image, config(relay, without_statement=True), requests)["none"])
    check(all(a.get(k) == VALUES[k] for k in DELETED), "MUTATION: with the statements taken out the plain record has every key, so the checks above can fail")
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
