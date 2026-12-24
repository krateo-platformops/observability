#!/usr/bin/env python3
"""Every identity provider action of the audit library keeps the exact client address (otel-collector-daemonset 0.1.65), or is named here as NOT meant to.

The library's list is FIXED here with the version it was read from (audit v0.32.0, idp.go, schema_gen.go: the writer identity_provider declares exactly these 16 names).
A new name in a later library version does not appear in this list by itself: when the library is raised, read idp.go again, change the list and the version, and
the test says which name the chart's default (addressMinimisation.audit.exactAddress.actions) still lacks. Until then it guards what is known.
  IDP_ACTIONS        the 16 names of v0.32.0: each one is in the chart's default, and in the rendered config
  NOT_ON_PURPOSE     names of the library that are deliberately NOT in the default: none (every identity provider event keeps the address, by decision)
  NOT_AN_ACTION      a name that the library REFUSES (its own test uses idp.admin.read as an example of a bad value, the writer's `action` enum has no such name):
                     it must not be in the default either, or the default would list an action that cannot exist
Run: python3 tests/address-idp-actions-render.py [repo-root]    Needs helm, PyYAML."""
import pathlib
import subprocess
import sys

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else ".").resolve()
LIBRARY_VERSION = "v0.32.0"
IDP_ACTIONS = ["idp.signin", "idp.signout", "idp.account.credential_set", "idp.account.credential_removed", "idp.account.reset_requested", "idp.account.email_changed",
               "idp.account.email_verified", "idp.account.profile_changed", "idp.account.setup_link_used", "idp.account.provider_linked", "idp.account.provider_unlinked",
               "idp.account.created", "idp.admin.create", "idp.admin.update", "idp.admin.delete", "idp.admin.action"]
NOT_ON_PURPOSE = {}  # name -> reason; empty on purpose
NOT_AN_ACTION = ["idp.admin.read", "idp.account", "idp.signin "]
failures = []


def check(ok, msg):
    print(("ok    " if ok else "FAIL  ") + msg, flush=True)
    if not ok:
        failures.append(msg)


def find(d, key):
    if isinstance(d, dict):
        if key in d:
            return d[key]
        for v in d.values():
            r = find(v, key)
            if r is not None:
                return r
    return None


vals = yaml.safe_load((ROOT / "charts/otel-collector-daemonset/values.yaml").read_text())
actions = ((find(vals, "addressMinimisation") or {}).get("audit") or {}).get("exactAddress", {}).get("actions") or []
check(len(actions) == len(set(actions)), f"the default list has no name twice ({len(actions)} names)")
missing = [a for a in IDP_ACTIONS if a not in actions and a not in NOT_ON_PURPOSE]
check(not missing, f"every identity provider action of the library ({LIBRARY_VERSION}, {len(IDP_ACTIONS)} names) keeps the exact address, or is named as not meant to ({missing})")
check(all(a in IDP_ACTIONS for a in actions if a.startswith("idp.")), f"the default lists no idp.* name the library does not have ({[a for a in actions if a.startswith('idp.') and a not in IDP_ACTIONS]})")
check(not [a for a in NOT_AN_ACTION if a in actions], "no name the library refuses is in the default")
check(not [a for a in NOT_ON_PURPOSE if a in actions], "a name that is 'not on purpose' is not in the default")
r = subprocess.run(["helm", "template", "t", str(ROOT / "charts/otel-collector-daemonset"), "-n", "krateo-system"], capture_output=True, text=True)
check(r.returncode == 0, f"the chart renders ({r.stderr[-150:]})")
# the render writes the names as one regular expression, a dot as two backslashes and a dot
for a in IDP_ACTIONS:
    esc = a.replace(".", "\\\\.")
    check(("|" + esc + "|") in r.stdout or ("(?:" + esc + "|") in r.stdout or ("|" + esc + ")") in r.stdout, f"{a} is in the rendered match expression")
print(f"{'FAIL' if failures else 'PASS'}: {len(failures)} failures")
sys.exit(1 if failures else 0)
