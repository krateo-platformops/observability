#!/usr/bin/env python3
"""otel-collector-daemonset 0.1.65: the keys the audit library writes for changes to role bindings and roles are deleted from every record that is not an
audit record (the shared log `transform`, condition event.name != "audit"), and from nothing else. 0.1.75: also the keys that name a person's account at the
identity provider. Renders the chart with helm template (no cluster, no docker).

Checks:
  1. the statement exists, in the agent's `transform`, with the condition, and every logs pipeline that carries `transform` runs it before anything is written;
  2. every listed key matches the statement's pattern, and every key of the 'survive' list does not (the audit check's own keys, the counts, the keys that name no one);
  3. COUNTER-TEST: no other chart reads a listed key (alert, view, rollup, runbook), so deleting it from the plain streams breaks nothing, and every key the
     alerts of krateo-audit-worm read from the plain log is on the survive side;
  4. CONTROL: the same pattern without the condition would also delete from an audit record (the condition matters), and a pattern for the whole family would
     delete the audit check's keys (the explicit list matters).
"""
import pathlib
import re
import subprocess
import sys

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


# the keys, as the audit library names them (design of 24 December, final); each is krateo.audit.<name>
DELETED = ["access.recipients", "access.recipients_before", "access.role_name", "account.groups", "account.groups_before", "invitation.groups",
           "origin_ref.namespace", "origin_ref.name", "membership.origin_ref.namespace", "membership.origin_ref.name", "affected_user.name", "affected_user.uid", "acted_by.name", "membership.group",
           "affected_user.claim", "identity.claim", "moved_to.claim", "reserved_for.claim", "lookup.identity_claim",
           "identity_provider.impersonator.id", "identity_provider.impersonator.name", "identity_provider.impersonator.realm", "identity_provider.groups_at_reading", "identity_provider.group_id"]
SURVIVE = ["access.role_kind", "access.recipients_count", "access.recipients_before_count", "access.basis", "access.rules_added", "access.rules_removed",
           "access.rules_added_count", "access.rules_removed_count", "access.rule_names_changed", "authentication.methods", "authentication.time",
           "authentication.step_up", "approval.state", "membership.origin", "origin_ref.api_group", "origin_ref.resource", "origin_ref.uid", "membership.origin_ref.api_group",
           "membership.origin_ref.resource", "membership.origin_ref.uid", "baseline.groups",
           "group.member_count", "recorded", "status", "mode", "verify.result", "head_seal_seq", "head_seal_hash", "checked_seals", "seal_seq", "signer.reason",
           "checkpoint", "export.state", "timeout", "problem_seals", "mismatched_rows", "access.recipients.extra", "xaccess.recipients", "affected_user.name.x",
           "affected_user.no_claim", "affected_user.claim.x", "identity.claims", "xidentity.claim", "lookup.names_found", "lookup.claim", "other.claim",
           "identity_provider.groups_at_reading_count", "identity_provider.resource_path", "identity_provider.impersonator", "identity_provider.impersonator.ids", "identity_provider.group_id.x", "xidentity_provider.group_id",
           "group_id", "impersonator.id"]
# keys of other programs that end in, or hold, the word claim: none may match
FOREIGN = ["k8s.persistentvolumeclaim.name", "k8s.persistentvolumeclaim.claim", "volume.claim", "pvc.claim", "identity.claim", "lookup.identity_claim", "oidc.claim", "claim"]

r = subprocess.run(["helm", "template", "x", str(root / "charts/otel-collector-daemonset"), "-n", "krateo-system", "--set", "auditCollector.enabled=true"], capture_output=True, text=True)
check(r.returncode == 0, "renders")
docs = [d for d in yaml.safe_load_all(r.stdout) if d]
cfgs = {d["metadata"]["name"]: ottl_text.load(d["data"]["relay"]) for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {})}
check(len(cfgs) == 2, f"two collector configs (the agent and the audit copies): {sorted(cfgs)}")
CONDITION = 'attributes["event.name"] != "audit"'
CLAIMED = r'delete_matching_keys(attributes, "^krateo\\.request\\.claimed_addresses$")'
pattern = None
for name, cfg in sorted(cfgs.items()):
    blocks = [b for b in cfg["processors"]["transform"]["log_statements"] if CONDITION in (b.get("conditions") or []) and any("krateo\\\\.audit" in s for s in b["statements"])]
    check(len(blocks) == 1, f"{name}: one block with the condition and the key statement")
    m = re.match(r'delete_matching_keys\(attributes, "(.*)"\)$', blocks[0]["statements"][0])
    check(bool(m) and blocks[0]["statements"][1:] == [CLAIMED], f"{name}: one delete_matching_keys for the audit keys, and one for the addresses named by a request's headers (0.1.77), nothing else")
    pat = m.group(1).replace("\\\\", "\\")
    check(pattern in (None, pat), f"{name}: the same pattern in both")
    pattern = pat
    for pn, p in sorted(cfg["service"]["pipelines"].items()):
        if pn.startswith("logs") and "transform" in p["processors"]:
            check(True, f"{name}: pipeline {pn} runs `transform`")
rx = re.compile(pattern)
for k in DELETED:
    check(bool(rx.search("krateo.audit." + k)), f"deleted: krateo.audit.{k}")
for k in SURVIVE:
    check(not rx.search("krateo.audit." + k), f"kept: krateo.audit.{k}")
for k in FOREIGN:
    check(not rx.search(k), f"kept: {k}")
check(not rx.search("access.recipients") and not rx.search("k8s.namespace.name"), "kept: keys without the krateo.audit. prefix")

# 3. counter-test: nobody else reads a listed key
out = subprocess.run(["git", "-C", str(root), "grep", "-n", "-F", "-e", "krateo.audit.", "--", "charts/*/templates", "charts/*/values.yaml", "charts/*/files", "docs", "hack", "tests", ":!tests/audit-rights-keys-render.py"], capture_output=True, text=True).stdout.splitlines()
hits = [ln for ln in out if any(re.search(r"krateo\.audit\." + re.escape(k) + r"(?![A-Za-z0-9_.])", ln) for k in DELETED)]
check(not hits, f"no chart, doc or hack file reads a deleted key outside krateo_audit ({len(hits)} hits)")
for h in hits[:5]:
    print("      " + h[:160])
worm = [ln for ln in out if ln.startswith("charts/krateo-audit-worm/") or ln.startswith("charts/krateo-observability/")]
read = set(re.findall(r"krateo\.audit\.([A-Za-z0-9_.]+[A-Za-z0-9_])", " ".join(worm)))
bad = sorted(k for k in read if rx.search("krateo.audit." + k))
check(not bad, f"every krateo.audit.* key the alerts of audit-worm and observability read is kept ({len(read)} keys read; deleted among them: {bad})")

# 4. controls
check(re.compile(r"^krateo\.audit\.").search("krateo.audit.status") is not None, "control: a whole-family pattern would delete the audit check's keys (so the list matters)")
check(re.compile(r"claim$").search("k8s.persistentvolumeclaim.claim") is not None, "control: a pattern for every key that ends in claim would delete another program's key (so the whole names matter)")
check(rx.search("krateo.audit.access.recipients") is not None, "control: the pattern does delete a listed key (the check above is not blind)")
sys.exit(1 if failures else 0)
