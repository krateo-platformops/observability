#!/usr/bin/env python3
"""Render-level properties of the export that helm-unittest cannot say. Needs helm and PyYAML.

  * nothing of the export renders unless export.enabled; the default render is the seal, the two verifiers (fast and full), the three compare Jobs (fast, night and full), scripts, the three ServiceAccounts (always rendered and always named) and eleven Alerts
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
check(names == sorted(["Alert/krateo-audit-worm-compare-mismatch", "Alert/krateo-audit-worm-compare-silent", "Alert/krateo-audit-worm-compare-unhealthy", "CronJob/krateo-audit-worm-compare", "CronJob/krateo-audit-worm-compare-night", "CronJob/krateo-audit-worm-compare-full", "ServiceAccount/krateo-audit-worm-compare",
                "Alert/krateo-audit-worm-chain-not-ok", "Alert/krateo-audit-worm-chain-shorter", "Alert/krateo-audit-worm-chain-unreadable", "Alert/krateo-audit-worm-sealer-error", "Alert/krateo-audit-worm-store-unreachable", "Alert/krateo-audit-worm-verifier-full-pass-stale", "Alert/krateo-audit-worm-verifier-out-of-time", "Alert/krateo-audit-worm-verifier-silent",
                "ConfigMap/krateo-audit-worm-scripts", "CronJob/krateo-audit-worm-seal", "CronJob/krateo-audit-worm-verify", "CronJob/krateo-audit-worm-verify-full", "ServiceAccount/krateo-audit-worm-seal", "ServiceAccount/krateo-audit-worm-verify"]), f"the default render is the seal, verify and compare Jobs, the scripts, their three ServiceAccounts and eleven Alerts: {names}")
check(not any("export" in n for n in names), "nothing named export in the default render")

docs, _ = render(*ENABLED)
cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-export"))
pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
produce, ship = pod["containers"]
penv = {e["name"]: e for e in produce["env"]}
senv = {e["name"]: e for e in ship["env"]}
check(not any(n.startswith("AWS_") or n in ("S3_ENDPOINT", "S3_BUCKET", "S3_PREFIX", "S3_REGION", "S3_PATH_STYLE") for n in penv), f"the database container has no store address or key (only the mode): {sorted(penv)}")
check(not any(n.startswith(("CH_", "CLICKHOUSE_")) for n in senv), f"the store container has no database variable: {sorted(senv)}")
check("CLICKHOUSE_PASSWORD" in penv and "secretKeyRef" in penv["CLICKHOUSE_PASSWORD"].get("valueFrom", {}), "the database password comes from a Secret reference")
check("AWS_SECRET_ACCESS_KEY" in senv and "secretKeyRef" in senv["AWS_SECRET_ACCESS_KEY"].get("valueFrom", {}), "the store key comes from a Secret reference")
check(all("value" not in e for n, e in {**penv, **senv}.items() if re.search(r"PASSWORD|SECRET|ACCESS_KEY", n)), "no secret-named variable has an inline value")
for c in (produce, ship):
    check(c["command"][0] in ("sh", "bash") and not c.get("args") and not any(re.search(r"(?i)pass|secret|key", a) for a in c["command"]),
          f"{c['name']}: a fixed command with no arguments that could carry a key: {c['command']}")
    check(c["securityContext"]["readOnlyRootFilesystem"] and c["securityContext"]["runAsNonRoot"] and c["securityContext"]["capabilities"]["drop"] == ["ALL"],
          f"{c['name']}: read-only root, non-root, no capabilities")
check(pod.get("serviceAccountName", "").endswith("-export") and pod.get("automountServiceAccountToken") is False
      and not any(d["kind"] in ("Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding") for d in docs),
      "its own ServiceAccount, always named, no token mounted, and no RBAC")


def always_named(ds, what):
    """Every CronJob names a ServiceAccount that the same render has."""
    sas = {d["metadata"]["name"] for d in ds if d["kind"] == "ServiceAccount"}
    for d in ds:
        if d["kind"] == "CronJob":
            ps = d["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            n = ps.get("serviceAccountName")
            check(ps.get("serviceAccount") == n, f"{what}: the CronJob {d['metadata']['name']} names it in both fields")
            check(n in sas, f"{what}: the CronJob {d['metadata']['name']} names a ServiceAccount that is rendered ({n})")


always_named(docs, "export on, signing off")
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


# the write-only setup: writer and reader apart, in the store and in the database
WO = ["-f", str(CHART / "ci" / "write-only-values.yaml")]
docs, err = render(*WO)
check(docs is not None, f"the write-only values render: {err[:200]}")
if docs:
    jobs = {d["metadata"]["name"]: d for d in docs if d["kind"] == "CronJob"}
    w = jobs["krateo-audit-worm-export"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    r = jobs["krateo-audit-worm-export-verify"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    wsh = {e["name"]: e for e in w["containers"][1]["env"]}
    rsh = {e["name"]: e for e in r["containers"][1]["env"]}
    wdb = {e["name"]: e for e in w["containers"][0]["env"]}
    rdb = {e["name"]: e for e in r["containers"][0]["env"]}
    check(wsh["S3_MODE"]["value"] == "writeOnly" and wdb["S3_MODE"]["value"] == "writeOnly", "the writer is in write-only mode in both containers")
    check(rsh["S3_MODE"]["value"] == "reader", "the verifier's store container is in reader mode")
    wsec = wsh["AWS_SECRET_ACCESS_KEY"]["valueFrom"]["secretKeyRef"]["name"]
    rsec = rsh["AWS_SECRET_ACCESS_KEY"]["valueFrom"]["secretKeyRef"]["name"]
    check(wsec != rsec, f"the writer's and the reader's store keys are two Secrets: {wsec} / {rsec}")
    wdbs = wdb["CLICKHOUSE_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"]
    rdbs = rdb["CLICKHOUSE_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"]
    check(wdbs != rdbs, f"the writer's and the verifier's database logins are two Secrets: {wdbs} / {rdbs}")
    check(wdb["EXPORT_TABLE"]["value"] != wdb["VERIFY_TABLE"]["value"], "the two tables differ")
    check(not any(n.startswith(("CH_", "CLICKHOUSE_")) for n in rsh), "the verifier's store container has no database variable")
    check(not any(n.startswith("AWS_") for n in rdb), "the verifier's database container has no store key")
    names2 = sorted(d["metadata"]["name"] for d in docs if d["kind"] == "Alert" and "export" in d["metadata"]["name"])
    check(any(n.endswith("export-unverified") for n in names2) and any(n.endswith("export-verifier-stale") for n in names2) and any(n.endswith("export-verify-findings") for n in names2),
          f"the verifier's three Alerts render: {names2}")
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("export-scripts"))
    check("export-verify.sh" in cm["data"], "the verifier script is in the scripts ConfigMap")
for bad_args, why in ((["--set", "export.verify.enabled=false"], "writeOnly without the verifier"),
                      (["--set", "export.s3.conditionalWrite=false"], "writeOnly without the conditional write"),
                      (["--set", "export.verify.credentials.existingSecret.name=audit-export-writer-keys"], "the reader's key being the writer's Secret")):
    extra_docs, extra_err = render(*WO, *bad_args)
    check(extra_docs is None and extra_err, f"refused: {why}")

# Every container and init container of every CronJob, in the default render and with the export and the signed head on, runs with the runtime's default
# seccomp profile, a group above 10000, a read-only root, no privilege escalation and no capability; the pod sets the profile too.
def hardening(docs):
    bad = []
    for d in docs:
        if d["kind"] != "CronJob":
            continue
        pod = d["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        if (pod.get("securityContext") or {}).get("seccompProfile", {}).get("type") != "RuntimeDefault":
            bad.append(d["metadata"]["name"] + ": pod seccomp")
        for c in pod.get("initContainers", []) + pod["containers"]:
            sc = c.get("securityContext") or {}
            if sc.get("seccompProfile", {}).get("type") != "RuntimeDefault":
                bad.append(f"{d['metadata']['name']}/{c['name']}: seccomp")
            if not (sc.get("runAsGroup", 0) > 10000 and sc.get("runAsUser", 0) > 10000):
                bad.append(f"{d['metadata']['name']}/{c['name']}: ids")
            if sc.get("readOnlyRootFilesystem") is not True or sc.get("allowPrivilegeEscalation") is not False or sc.get("capabilities", {}).get("drop") != ["ALL"]:
                bad.append(f"{d['metadata']['name']}/{c['name']}: root, escalation or capabilities")
    return bad


CP_ON = ["--set", "checkpoint.enabled=true", "--set", "checkpoint.signer.transit.address=https://key-service.example:8200", "--set", "checkpoint.signer.transit.keyName=audit-checkpoint",
         "--set", "checkpoint.signer.transit.auth.sealRole=seal", "--set", "checkpoint.signer.transit.auth.verifyRole=verify", "--set", "checkpoint.signer.transit.auth.audience=audit-worm"]
for label, args in (("default", []), ("export and signed head on", [*ENABLED, *CP_ON])):
    hd, he = render(*args)
    check(hd is not None, f"the {label} render works {he[:200]}")
    if hd is not None:
        n = sum(len(d["spec"]["jobTemplate"]["spec"]["template"]["spec"].get("initContainers", [])) + len(d["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]) for d in hd if d["kind"] == "CronJob")
        check(n >= 2 and not hardening(hd), f"the {label} render: {n} containers all run hardened {hardening(hd)}")
        if label != "default":
            planted = [d for d in hd]
            import copy as _c
            pl = _c.deepcopy(planted)
            for d in pl:
                if d["kind"] == "CronJob":
                    d["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["securityContext"].pop("seccompProfile")
                    break
            check(bool(hardening(pl)), "a container without the seccomp profile is seen by the check")


# ---- the signature of the export (export.signing): off by default, and when on the three kinds of credential stay apart
SIGNED = ["-f", str(CHART / "ci" / "signed-export-values.yaml")]
dsign, _ = render(*ENABLED)
pod0 = next(d for d in dsign if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-export"))["spec"]["jobTemplate"]["spec"]["template"]["spec"]
check([c["name"] for c in pod0["containers"]] == ["produce", "ship"], f"signing off: the export pod is the two containers it was: {[c['name'] for c in pod0['containers']]}")
check(not any(d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-export-keys") for d in dsign) and not any(d["kind"] == "Alert" and d["metadata"]["name"].endswith("export-unsigned") for d in dsign),
      "signing off: no pinned-keys ConfigMap and no unsigned-day Alert")
check(pod0.get("serviceAccountName", "").endswith("-export") and not any(v["name"] == "token" for v in pod0.get("volumes", [])), "signing off: the pod still names its ServiceAccount, and has no token volume")
always_named(dsign, "signing off (enabled export)")
env0 = {c["name"]: {e["name"]: e.get("value", "") for e in c.get("env", [])} for c in pod0["containers"]}
check(env0["produce"].get("SIGN_ENABLED") == "0", "signing off: SIGN_ENABLED=0 in the producer")
dsg, esg = render(*SIGNED)
always_named(dsg, "signing on")
check(dsg is not None, f"the signed render works {esg[:300]}")
if dsg is not None:
    pod = next(d for d in dsg if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-export"))["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    byname = {c["name"]: c for c in pod["containers"]}
    check(list(byname) == ["produce", "ship", "sign", "check"], f"signing on: produce, ship, sign and check: {list(byname)}")
    en = {n: {e["name"]: e for e in c.get("env", [])} for n, c in byname.items()}
    mt = {n: {m["name"] for m in c.get("volumeMounts", [])} for n, c in byname.items()}
    check(not any(k.startswith(("BAO_", "JWT")) for k in en["produce"]) and "token" not in mt["produce"], "the database container has no key service setting and no token")
    check(not any(k.startswith(("BAO_", "JWT", "CH_", "CLICKHOUSE_")) for k in en["ship"]) and "token" not in mt["ship"], "the store container has no key service setting, no database variable, no token")
    check(not any(k.startswith(("CH_", "CLICKHOUSE_", "AWS_")) for k in en["sign"]) and not any("valueFrom" in e for e in en["sign"].values()) and "token" in mt["sign"] and "keys" not in mt["sign"],
          "the signing step holds the token and no Secret at all: no database login, no store key")
    check(en["check"] == {} and "token" not in mt["check"] and mt["check"] == {"scripts", "work", "keys"}, f"the check step holds no environment and no token, only the pinned keys: {mt['check']}")
    check(en["produce"]["SIGN_ENABLED"]["value"] == "1" and en["produce"]["HEADS_TABLE"]["value"] == "krateo_audit_checkpoint", "the producer is told to sign and where the signed heads are")
    check(en["sign"]["KEY_NAME"]["value"] == "audit-manifest" and en["sign"]["BAO_ROLE"]["value"] == "audit-export" and en["sign"]["KEY_NAME"]["value"] != "audit-checkpoint", "the signing step uses the export's own key and role, not the heads'")
    check(pod.get("serviceAccountName", "").endswith("-export") and pod.get("automountServiceAccountToken") is False, "its own ServiceAccount, and the automatic token off")
    tok = next(v for v in pod["volumes"] if v["name"] == "token")["projected"]["sources"][0]["serviceAccountToken"]
    check(tok["audience"] == "audit-worm" and tok["expirationSeconds"] <= 600, f"the projected token has the dedicated audience and a short life: {tok}")
    check(any(d["kind"] == "ServiceAccount" and d["metadata"]["name"].endswith("-export") for d in dsg), "the ServiceAccount is rendered")
    km = next(d for d in dsg if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-export-keys"))
    check("audit-manifest.v1.pem" in km["data"] and "BEGIN PUBLIC KEY" in km["data"]["audit-manifest.v1.pem"] and "PRIVATE" not in str(km["data"]), "the pinned public key is in the keys ConfigMap, and no private key")
    check(any(d["kind"] == "Alert" and d["metadata"]["name"].endswith("export-unsigned") for d in dsg), "the unsigned-day Alert exists once signing is configured")
    cm = next(d for d in dsg if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("export-scripts"))
    check("export-sign.sh" in cm["data"] and "export-check.sh" in cm["data"], "the two scripts are in the scripts ConfigMap")
    check(not any("PRIVATE KEY" in str(d) for d in dsg), "no private key anywhere in the render")
for bad_args, why in ((["--set", "export.signing.keyName=audit-checkpoint"], "the manifest key being the heads' key"),
                      (["--set", "export.signing.role="], "signing without a role"),
                      (["--set", "export.signing.keyName="], "signing without a key name"),
                      (["--set", "export.signing.publicKeys=null"], "signing without a pinned key"),
                      (["--set", "checkpoint.signer.transit.auth.audience="], "signing without a dedicated audience"),
                      (["--set", "checkpoint.signer.transit.address="], "signing without the key service's address"),
                      (["--set", "export.signing.keyName=another-key"], "a pinned key that is not a version of the named key")):
    xd, xe = render(*SIGNED, *bad_args)
    check(xd is None and xe, f"refused: {why}")


# ---- suspend: false is RENDERED on every CronJob (a restore that pauses the composition by hand resumes only the fields the chart renders)
for label, args in (("default", []), ("export and its verifier", ENABLED), ("signed", SIGNED)):
    dd, _ = render(*args)
    cjs = [d for d in (dd or []) if d["kind"] == "CronJob"]
    # the full compare is the one CronJob that is rendered suspended: it is started by hand
    check(bool(cjs) and all(d["spec"].get("suspend") is (d["metadata"]["name"].endswith("-compare-full")) for d in cjs), f"{label}: every CronJob renders suspend: false explicitly, the full compare suspend: true ({[d['metadata']['name'] for d in cjs if d['spec'].get('suspend') is not d['metadata']['name'].endswith('-compare-full')]} do not)")

# ---- the service name the Alerts select on, and how often they look (HyperDX reads one whole interval aligned to UTC, so a long interval reports late)
import re
for label, args in (("default", []), ("signed export, verifier on", [*SIGNED, "--set", "export.verify.enabled=true", "--set", "export.verify.credentials.existingSecret.name=audit-export-reader-keys"]),
                    ("nameOverride and another release", ["--set", "nameOverride=audit-chain", *SIGNED, "--set", "export.verify.enabled=true", "--set", "export.verify.credentials.existingSecret.name=audit-export-reader-keys"])):
    dd, err = render(*args)
    check(dd is not None, f"{label}: renders {err[:100]}")
    if not dd:
        continue
    cjs = [d for d in dd if d["kind"] == "CronJob"]
    alerts = [d for d in dd if d["kind"] == "Alert"]
    svc = "audit-chain" if "nameOverride=audit-chain" in args else "krateo-audit-worm"
    check(len(cjs) == (8 if label != "default" else 6), f"{label}: {len(cjs)} CronJobs")
    got = {d["metadata"]["name"]: d["spec"]["jobTemplate"]["spec"]["template"]["metadata"].get("annotations", {}).get("resource.opentelemetry.io/service.name") for d in cjs}
    check(bool(cjs) and all(v == svc for v in got.values()), f"{label}: every pod template (seal, verify, export...) carries the service-name annotation '{svc}': {got}")
    names = {m for d in alerts for m in re.findall(r"ServiceName = '([^']*)'", d["spec"]["where"])}
    check(names == {svc}, f"{label}: every ServiceName in every Alert's where is the annotation's value: {names}")
    check(all(d["spec"]["interval"] == "15m" for d in alerts), f"{label}: every Alert is evaluated every 15m: {sorted({d['spec']['interval'] for d in alerts})}")
    # HyperDX fires an "above" alert at value >= threshold and a "below" alert at value < threshold. The where of every Alert is either a plain filter or a gate (a subquery over the whole table):
    # a quiet case has no matching row (value 0) and a firing case has many (a gate that holds counts every row of the window). Over those two cases the Alert must be quiet, then fire.
    def fires(d, value):
        thr = d["spec"]["threshold"]
        return value >= thr if d["spec"]["thresholdType"] == "above" else value < thr
    for d in alerts:
        w, below = d["spec"]["where"], d["spec"]["thresholdType"] == "below"
        # an "above" Alert is quiet at 0 rows and fires at many; a "below" Alert is the other way round
        quiet, firing = (1000, 0) if below else (0, 1000)
        check(not fires(d, quiet) and fires(d, firing) and d["spec"]["threshold"] == 1,
              f"{label}: {d['metadata']['name']} is quiet at {quiet} rows and fires at {firing} (threshold {d['spec']['threshold']} {d['spec']['thresholdType']}, must be 1)")

# the look-back of the export Alerts must be longer than a day when a job runs daily
xd, xe = render(*ENABLED, "--set", "export.alerting.failedWindow=1d")
check(xd is None and "failedWindow" in (xe or ""), "failedWindow 1d with a daily export is refused")
xd, xe = render(*ENABLED, "--set", "export.alerting.failedWindow=1d", "--set", "export.schedule=17 */6 * * *")
check(xd is not None, "failedWindow 1d with a schedule that is not once a day is not refused")
xd, xe = render(*ENABLED)
check(xd is not None and any("INTERVAL 172800 SECOND" in d["spec"]["where"] for d in xd if d["kind"] == "Alert"), "the default look-back is 2 days")

# ---- the two speeds of the verifier: one pod template, two CronJobs
dv, _ = render()
jobs_v = {d["metadata"]["name"]: d for d in dv or [] if d["kind"] == "CronJob"}
fast, full = jobs_v.get("krateo-audit-worm-verify"), jobs_v.get("krateo-audit-worm-verify-full")
check(bool(fast) and bool(full), "the fast and the full verifier are two CronJobs")
if fast and full:
    def env_of(cj):
        c = next(c for c in cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"] if c["name"] == "verify")
        return {e["name"]: e.get("value") for e in c.get("env", [])}
    check(env_of(fast)["VERIFY_MODE"] == "fast" and env_of(full)["VERIFY_MODE"] == "full", "VERIFY_MODE is fast on the hourly one and full on the daily one")
    check(env_of(fast)["VERIFY_FAST_WINDOW_HOURS"] == "26" and env_of(full)["VERIFY_BATCH_SEALS"] == "1000", "the window and the batch size reach the script")
    check(fast["spec"]["schedule"] == "7 * * * *" and full["spec"]["schedule"] == "37 4 * * *", "schedules: hourly at minute 7, and daily at 04:37 UTC (neither on a sealer minute)")
    check(full["spec"]["concurrencyPolicy"] == "Forbid" and full["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"] == 14400, "the full run has its own deadline and Forbid")
    check(fast["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"] == 300, "the fast run keeps its deadline")
    check(fast["spec"]["suspend"] is False and full["spec"]["suspend"] is False, "both render suspend: false")
    # the alerts select on the service name the pod template carries; the schedule is read in the configured zone
    for cj, nm in ((fast, "verify"), (full, "verify-full")):
        ann = cj["spec"]["jobTemplate"]["spec"]["template"]["metadata"].get("annotations", {}).get("resource.opentelemetry.io/service.name")
        check(ann == "krateo-audit-worm", f"the {nm} CronJob's pod template carries service.name krateo-audit-worm: {ann}")
        check(cj["spec"].get("timeZone") == "Etc/UTC", f"the {nm} CronJob carries spec.timeZone Etc/UTC: {cj['spec'].get('timeZone')}")
for args, why in ((["--set", "verify.fastWindowHours=24"], "a fast window shorter than the gap a daily full run can leave"),):
    xd, xe = render(*args)
    check(xd is None and "fastWindowHours" in (xe or ""), f"refused: {why}")
xd, xe = render("--set", "verify.full.schedule=0 */6 * * *", "--set", "verify.fastWindowHours=3")
check(xd is not None, "a schedule the chart cannot judge is not refused")

# The line a job writes is built by SQL from a shell string: `emit SERVICE STATUS SEV NUM BODY ",'key','value',..."`. The shell can be right and the SQL wrong (a doubled quote made every verdict
# unreadable in 0.2.3's first run, and nothing on a developer's machine saw it). Every emit argument of the three scripts must be an even run of 'key','value' entries that ends exactly at the
# argument's closing quote; ${X:+...} counts as its text and every other expansion as one value. Run on the broken commit, this check fails on verify.sh.
_cm = yaml.safe_load(subprocess.run(["helm", "template", "audit", str(CHART), "--show-only", "templates/configmap-scripts.yaml"], capture_output=True, text=True).stdout)["data"]
_pairs = re.compile(r"^(,'[A-Za-z0-9_.]+','[^']*')*$")
_emit = re.compile(r'\bemit\s+(?:"[^"]*"|\S+)\s+(?:"[^"]*"|\S+)\s+(?:"[^"]*"|\S+)\s+(?:"[^"]*"|\S+)\s+"[^"]*"\s+"(,\'.*)$')
_seen = _bad = 0
for _name in ("seal.sh", "verify.sh", "lib.sh"):
    for _no, _line in enumerate(_cm[_name].split("\n"), 1):
        _m = _emit.search(_line)
        if not _m or _line.lstrip().startswith("#"):
            continue
        _arg = _m.group(1)
        for _ in range(4):
            _arg = re.sub(r"\$\{[A-Za-z_]+:\+([^{}]*)\}", r"\1", _arg)
            _arg = re.sub(r"\$\([^()]*\)", "V", _arg)
        _arg = re.sub(r"\$\{[^{}]*\}", "V", _arg)
        _arg = re.sub(r"\$[A-Za-z_][A-Za-z_0-9]*", "V", _arg).split('"')[0]
        _seen += 1
        if not _pairs.match(_arg):
            _bad += 1
            check(False, f"{_name} line {_no}: the emit argument is not key/value pairs ending at its closing quote: ...{_arg[-100:]}")
check(_seen >= 10 and _bad == 0, f"every emit argument of the scripts is well formed key/value pairs ({_seen} checked, {_bad} malformed)")

# the images the tests pull: the words of a registry's refusal are recognised, every image the tests use has a pinned second source (offline)
_im = subprocess.run([sys.executable, "-I", str(pathlib.Path(__file__).resolve().parent / "images.py"), "selftest"], capture_output=True, text=True)
for _l in _im.stdout.splitlines():
    if _l.startswith("FAIL"):
        check(False, "images.py: " + _l[6:])
check(_im.returncode == 0, "tests/images.py selftest passes (refusal words, pins for every image the tests use)")

# 0.2.3: a declared MaintenanceWindow holds back the incident of every Alert that does not say maintenancePolicy: Ignore. Exactly the Alerts that report damage say it;
# the ones whose ordinary cause is a restart or a slow database do not.
# compare-mismatch is damage (a row the sealed copy holds is gone or changed in the source), so it says Ignore; compare-silent and compare-unhealthy (the compare did not run, or could not read) are the
# kind a restart or a slow database explains, so they do not.
IGNORE = {"chain-not-ok", "chain-shorter", "chain-unreadable", "sealer-error", "compare-mismatch"}
IGNORE_CP = {"checkpoint-invalid", "checkpoint-key-unpinned"}
SUPPRESS = {"verifier-silent", "store-unreachable", "verifier-full-pass-stale", "verifier-out-of-time", "compare-silent", "compare-unhealthy"}
SUPPRESS_CP = {"signer-unavailable", "head-stale"}
for label, args, want_ign, want_sup in (("default", [], IGNORE, SUPPRESS), ("signed head on", CP_ON, IGNORE | IGNORE_CP, SUPPRESS | SUPPRESS_CP)):
    md, _ = render(*args)
    al = {d["metadata"]["name"].removeprefix("krateo-audit-worm-"): d for d in md if d["kind"] == "Alert"}
    got_ign = {n for n, d in al.items() if d["spec"].get("maintenancePolicy") == "Ignore"}
    got_other = {n for n, d in al.items() if d["spec"].get("maintenancePolicy") not in (None, "Suppress")}
    check(got_ign == want_ign and set(al) == want_ign | want_sup and got_other == got_ign,
          f"{label}: Ignore on exactly {sorted(want_ign)}, not on {sorted(want_sup)} (rendered {sorted(al)}, Ignore {sorted(got_ign)})")

docs0, _ = render()
# 0.2.3: a pass cut short by its budget reports the head of the part it read; chain-shorter leaves such lines out of both of its sides
cs = next(d for d in docs0 if d["kind"] == "Alert" and d["metadata"]["name"].endswith("-chain-shorter"))
check(cs["spec"]["where"].count("krateo.audit.verify.complete') != '0'") == 2, "chain-shorter leaves lines of a cut-short pass out of both sides")

sys.exit(1 if FAILS else 0)
