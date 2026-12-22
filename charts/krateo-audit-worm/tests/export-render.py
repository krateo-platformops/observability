#!/usr/bin/env python3
"""Render-level properties of the export that helm-unittest cannot say. Needs helm and PyYAML.

  * nothing of the export renders unless export.enabled; the default render is the seal, verify, scripts and two Alerts, as before
  * the database container and the store container hold apart: the first has no store variable, the second no database one
  * no Secret value is inline anywhere in the render, and no command or argument carries one
  * the pre-image the export streams is the one the chart's row_hash hashes
Run from anywhere: python3 charts/krateo-audit-worm/tests/export-render.py
"""
import pathlib
import re
import subprocess
import sys

import yaml

CHART = pathlib.Path(__file__).resolve().parents[1]
FAILS = []


def check(cond, what):
    print(("PASS  " if cond else "FAIL  ") + what)
    if not cond:
        FAILS.append(what)


def render(*args):
    out = subprocess.run(["helm", "template", "audit", str(CHART), "--namespace", "obs", *args], capture_output=True, text=True)
    if out.returncode != 0:
        return None, out.stderr
    return [d for d in yaml.safe_load_all(out.stdout) if d], ""


ENABLED = ["-f", str(CHART / "ci" / "enabled-values.yaml")]

docs, _ = render()
names = sorted(f"{d['kind']}/{d['metadata']['name']}" for d in docs)
check(names == ["Alert/krateo-audit-worm-chain-not-ok", "Alert/krateo-audit-worm-verifier-silent", "ConfigMap/krateo-audit-worm-scripts",
                "CronJob/krateo-audit-worm-seal", "CronJob/krateo-audit-worm-verify"], f"the default render is the seal, verify, scripts and two Alerts: {names}")
check(not any("export" in n for n in names), "nothing named export in the default render")

docs, _ = render(*ENABLED)
cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-export"))
pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
produce, ship = pod["containers"]
penv = {e["name"]: e for e in produce["env"]}
senv = {e["name"]: e for e in ship["env"]}
check(not any(n.startswith(("AWS_", "S3_")) for n in penv), f"the database container has no store variable: {sorted(penv)}")
check(not any(n.startswith(("CH_", "CLICKHOUSE_")) for n in senv), f"the store container has no database variable: {sorted(senv)}")
check("CLICKHOUSE_PASSWORD" in penv and "secretKeyRef" in penv["CLICKHOUSE_PASSWORD"].get("valueFrom", {}), "the database password comes from a Secret reference")
check("AWS_SECRET_ACCESS_KEY" in senv and "secretKeyRef" in senv["AWS_SECRET_ACCESS_KEY"].get("valueFrom", {}), "the store key comes from a Secret reference")
check(all("value" not in e for n, e in {**penv, **senv}.items() if re.search(r"PASSWORD|SECRET|ACCESS_KEY", n)), "no secret-named variable has an inline value")
for c in (produce, ship):
    check(c["command"][0] in ("sh", "bash") and not c.get("args") and not any(re.search(r"(?i)pass|secret|key", a) for a in c["command"]),
          f"{c['name']}: a fixed command with no arguments that could carry a key: {c['command']}")
    check(c["securityContext"]["readOnlyRootFilesystem"] and c["securityContext"]["runAsNonRoot"] and c["securityContext"]["capabilities"]["drop"] == ["ALL"],
          f"{c['name']}: read-only root, non-root, no capabilities")
check(pod.get("serviceAccountName") in (None, "default") and not any(d["kind"] in ("Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding") for d in docs),
      "no service account and no RBAC")
rendered = yaml.safe_dump_all(docs)
check(not re.search(r"-----BEGIN|AKIA[0-9A-Z]{12}", rendered), "no key material in the render")

# the pre-image of the export is the one row_hash hashes
cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-scripts") and "schema.sql" in d["data"])
m = re.search(r"SHA256\((concat\(.*?\))\)\)\) AS row_hash", cm["data"]["schema.sql"], re.S)
norm = lambda t: re.sub(r"\s+", "", t)
export_cm = next(d for d in docs if d["metadata"]["name"].endswith("-export-scripts"))
check(bool(m) and norm(m.group(1)) in norm(export_cm["data"]["export-stream.sql"]),
      "export-stream.sql builds the pre-image exactly as the row_hash of schema.sql does")

# every image the export runs is declared, so the chart-images check can verify it
chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
declared = set(chart["annotations"]["krateo.io/images"].split())
for c in (produce, ship):
    check(c["image"] in declared, f"{c['image']} is declared in krateo.io/images")

# the schema refuses what it should
for bad, what in (("export.bogus=1", "an unknown key"), ("export.lock.mode=WORM", "an unknown lock mode"), ("export.lock.retentionDays=0", "zero days"),
                  ("export.s3=oops", "a string where an object belongs")):
    docs2, err = render(*ENABLED, "--set", bad)
    check(docs2 is None, f"the schema refuses {what} ({bad})")

# the lock's guards are render-time refusals
for flags, what in ((["export.lock.enabled=true", "export.lock.mode=COMPLIANCE", "export.lock.retentionDays=40"], "COMPLIANCE without the days repeated"),
                    (["export.lock.enabled=true", "export.lock.mode=COMPLIANCE", "export.lock.retentionDays=40", "export.lock.confirmRetentionDays=41"], "COMPLIANCE with other days repeated"),
                    (["export.lock.enabled=true", "export.lock.retentionDays=5"], "a short retention without the test switch"),
                    (["export.lock.enabled=true", "export.lock.mode=COMPLIANCE", "export.lock.retentionDays=5", "export.lock.confirmRetentionDays=5", "export.lock.allowShortRetention=true"], "the test switch together with COMPLIANCE")):
    docs2, err = render(*ENABLED, *sum((["--set", f] for f in flags), []))
    check(docs2 is None, f"the render refuses {what}")
docs2, err = render(*ENABLED, "--set", "export.lock.enabled=true", "--set", "export.lock.retentionDays=1", "--set", "export.lock.allowShortRetention=true")
check(docs2 is not None, "a one-day GOVERNANCE lock renders with the test switch")
docs2, err = render(*ENABLED, "--set", "export.lock.enabled=true", "--set", "export.lock.mode=COMPLIANCE", "--set", "export.lock.retentionDays=40", "--set", "export.lock.confirmRetentionDays=40")
check(docs2 is not None, "COMPLIANCE renders when the days are repeated")

sys.exit(1 if FAILS else 0)
