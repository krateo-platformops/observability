#!/usr/bin/env python3
"""The backup alerts find a run's log lines when they come through the REAL node agent, on kind.

Why this exists: backup-alerts-docker.py puts rows into otel_logs by hand with ServiceName = 'krateo-store-backup'. On a real platform the
node agent (otel-collector-daemonset, k8sattributes) takes service.name from the label app.kubernetes.io/instance BEFORE
app.kubernetes.io/name, and through core-provider the instance is "krateo-store-backup-<8 characters>", so the alerts looked for a name no row
had. Nothing checked what ServiceName a pod really gets. This does.

kind, one node. Installed: ClickHouse and the export stand-in (the helpers of tests/export-identity-kind.py), the node agent (this checkout,
real filelog and k8sattributes), then krateo-store-backup as release "krateo-store-backup-a1b2c3d4" (alerting rendered with helm template: the
Alert CRD is not installed here) with a set whose object store does not exist. Asserted, over otel_logs and the RENDERED alerts, evaluated by
HyperDX's rule (count of rows in the interval where the `where` holds; above is >= threshold, below is < threshold):

  CONTROL  a pod with the release's labels and WITHOUT the annotation prints a failed run line: ServiceName is the release name with its ending,
           and the `failed` alert does NOT fire (this is the fault, and it shows the test can see it);
  1. the real Job of the set fails by itself (store unreachable): its krateo.backup.run line with result failed is stored under ServiceName
     krateo-store-backup, and `failed` FIRES;
  2. a pod with the same labels and annotation prints the success line of a run: `failed` clears and `stale` is quiet;
  3. krateo-audit-worm in the same cluster, as release "krateo-audit-worm-c9d8e7f6" (its Alerts and the queries in its README select on ServiceName too): the
     real seal Job and the real verify Job each write their line, stored under ServiceName krateo-audit-worm; CONTROL: the same two Jobs with nothing but
     the annotation taken off are stored under the release name.

Run: python3 charts/krateo-store-backup/tests/alerts-through-collector-kind.py [repo-root] [--keep]     Needs docker, kind, kubectl, helm, PyYAML.
Exit 0 = all passed.
"""
import importlib.util
import json
import os
import pathlib
import secrets
import subprocess
import sys
import time
import uuid

import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ROOT = pathlib.Path(next((a for a in sys.argv[1:] if not a.startswith("--")), pathlib.Path(__file__).resolve().parents[3])).resolve()
sys.path.insert(0, str(ROOT / "tests"))
import chart_schema  # noqa: E402
spec = importlib.util.spec_from_file_location("eik", ROOT / "tests" / "export-identity-kind.py")
eik = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eik)
eik.CLUSTER = "abk-" + uuid.uuid4().hex[:6]
NS, BK = eik.NS, "bk"
REL, REL_CONTROL = "krateo-store-backup-a1b2c3d4", "krateo-store-backup-e5f6a7b8"
CHART = ROOT / "charts" / "krateo-store-backup"
ANN = "resource.opentelemetry.io/service.name"
SVC = "krateo-store-backup"
WORM_REL, WORM_SVC = "krateo-audit-worm-c9d8e7f6", "krateo-audit-worm"
WORM_CHART = ROOT / "charts" / "krateo-audit-worm"
WORM_LINES = {"seal": "krateo-audit-sealer", "verify": "krateo-audit-verifier"}   # job: the service.name inside its own line
FAILS = []


def check(ok, msg, detail=""):
    print(("PASS " if ok else "FAIL ") + msg + ("" if ok or not detail else f"  [{detail}]"), flush=True)
    if not ok:
        FAILS.append(msg)


def values(**extra):
    v = {"s3": {"endpoint": f"http://store.{BK}.svc:9000", "bucket": "bk", "prefix": "pre"},
         "credentials": {"existingSecret": {"name": "s3keys"}},
         "clickhouse": {"host": f"ch.{NS}.svc", "credentialsSecret": {"name": "chcreds"}},
         "networkPolicy": {"enabled": False}, "pollSeconds": 1,
         "sets": [{"name": "audit", "databases": ["default"], "schedule": "0 * * * *", "retentionDays": 30, "maxAge": "2h"}]}
    v.update(extra)
    return v


def render(release, **extra):
    f = eik.WORK / f"values-{release}.yaml"
    f.write_text(yaml.safe_dump(values(**extra)))
    out = eik.sh("helm", "template", release, str(CHART), "-n", BK, "-f", str(f))
    return [d for d in yaml.safe_load_all(out) if d]


def kbk(*a, **kw):
    return eik.kc(*a, ns=BK, **kw)


def line(result):
    return json.dumps({"event": "krateo.backup.run", "set": "audit", "result": result, "reason": "" if result == "success" else "backup_failed",
                       "kind": "full", "backup_id": "x", "rows": 1, "bytes": 1, "duration_seconds": 1}, separators=(",", ":"))


def printer_pod(name, tmpl_meta, text, annotated):
    meta = {"name": name, "namespace": BK, "labels": dict(tmpl_meta["labels"])}
    if annotated:
        meta["annotations"] = dict(tmpl_meta["annotations"])
    return {"apiVersion": "v1", "kind": "Pod", "metadata": meta,
            "spec": {"restartPolicy": "Never", "containers": [{
                "name": "p", "image": eik.PY, "imagePullPolicy": "IfNotPresent", "env": [{"name": "LINE", "value": text}],
                "command": ["python3", "-c", "import os,time; print(os.environ['LINE'], flush=True); time.sleep(120)"]}]}}


def service_names(result):
    q = ("SELECT DISTINCT ServiceName AS s FROM default.otel_logs WHERE position(Body, 'krateo.backup.run') > 0 "
         f"AND position(Body, '\"result\":\"{result}\"') > 0 AND position(Body, '\"event\"') > 0")
    return sorted(r["s"] for r in eik.ch_rows(q) if not r["s"].startswith("krateo-llm"))


def wait_names(result, want_any, timeout=240):
    end = time.time() + timeout
    got = []
    while time.time() < end:
        got = service_names(result)
        if want_any(got):
            return got
        time.sleep(5)
    return got


def fires(alert):
    s = alert["spec"]
    iv = {"15m": "15 MINUTE"}[s["interval"]]
    n = int(eik.ch_rows(f"SELECT count() AS n FROM default.otel_logs WHERE Timestamp >= now() - INTERVAL {iv} AND ({s['where']})")[0]["n"])
    return (n < s["threshold"] if s["thresholdType"] == "below" else n >= s["threshold"]), n


def pull(image, tries=4):
    """docker pull with a few tries (a registry that answers badly for a minute is not a failed test)."""
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
        return
    for n in range(tries):
        r = subprocess.run(["docker", "pull", "-q", image], capture_output=True, text=True)
        if r.returncode == 0:
            return
        print(f"pull of {image} failed (try {n + 1} of {tries}): {(r.stderr or r.stdout).strip()[-200:]}", flush=True)
        if image == lab.S3CLI:
            lab.ensure_s3cli()  # its registry has an anonymous data limit; for that refusal the same image comes from Docker Hub
            return
        time.sleep(5 * (n + 1))
    raise SystemExit(f"cannot pull {image}")


def load(image, n):
    """Into the kind node, as an archive of the node's platform (a multi-platform image does not load by name on every Docker)."""
    tar = str(eik.WORK / f"image-{n}.tar")
    plat = eik.sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", image).strip()
    eik.sh("docker", "save", "--platform", plat, "-o", tar, image)
    eik.sh("kind", "load", "image-archive", "--name", eik.CLUSTER, tar)


def redact(text, *words):
    for w in words:
        if w:
            text = text.replace(w, "***")
    return text


def diagnose(job, *secrets_):
    """What a Job that does not end was waiting for: the pod's phase, each container's waiting/terminated reason and message, the last 20
    events of the namespace, the last 40 log lines of every container. Test values only, redacted anyway."""
    out = [f"--- diagnostics for job {job} ---"]
    try:
        pods = json.loads(kbk("get", "pods", "-l", f"job-name={job}", "-o", "json")).get("items", [])
        out.append(f"{len(pods)} pod(s)")
        for p in pods:
            nm = p["metadata"]["name"]
            out.append(f"pod {nm}: phase={p['status'].get('phase')} reason={p['status'].get('reason')} message={p['status'].get('message')}")
            for c in p["status"].get("conditions", []):
                if c.get("status") != "True":
                    out.append(f"  condition {c['type']}={c['status']}: {c.get('reason')} {c.get('message')}")
            for kind in ("initContainerStatuses", "containerStatuses"):
                for cs in p["status"].get(kind, []):
                    st = cs.get("state", {})
                    w, t = st.get("waiting"), st.get("terminated")
                    out.append(f"  {kind[:-8]} {cs['name']} image={cs.get('image')} ready={cs.get('ready')} restarts={cs.get('restartCount')} "
                               + (f"waiting {w.get('reason')}: {w.get('message')}" if w else "") + (f"terminated {t.get('reason')} exit={t.get('exitCode')}: {t.get('message')}" if t else "")
                               + ("running" if st.get("running") else ""))
            names = [c["name"] for c in p["spec"].get("initContainers", [])] + [c["name"] for c in p["spec"]["containers"]]
            for c in names:
                r = subprocess.run(["kubectl", "--kubeconfig", eik.KC, "--context", f"kind-{eik.CLUSTER}", "-n", BK, "logs", nm, "-c", c, "--tail=40"],
                                   capture_output=True, text=True)
                out.append(f"  --- last 40 lines of {nm}/{c} (rc {r.returncode}) ---\n" + (r.stdout or r.stderr).rstrip())
        out.append("--- last 20 events of the namespace ---")
        out.append("\n".join(kbk("get", "events", "--sort-by=.lastTimestamp").strip().splitlines()[-20:]))
    except BaseException as e:   # a diagnosis never hides the real failure
        out.append(f"(diagnostics incomplete: {str(e)[-300:]})")
    print(redact("\n".join(out), *secrets_), flush=True)


def job_end(name, timeout=420):
    """'succeeded', 'failed', or '' if the Job has not ended in time."""
    end = time.time() + timeout
    while time.time() < end:
        st = json.loads(kbk("get", "job", name, "-o", "json")).get("status", {})
        if st.get("failed") or st.get("succeeded"):
            return "failed" if st.get("failed") else "succeeded"
        time.sleep(5)
    return ""


def worm_values():
    never = "0 0 31 2 *"   # a date that never comes: only the Jobs made here run
    f = eik.WORK / "values-worm.yaml"
    f.write_text(yaml.safe_dump({"clickhouse": {"host": f"ch.{NS}.svc", "credentialsSecret": {"name": "chcreds"}}, "seal": {"schedule": never, "lagSeconds": 5},
                                 "verify": {"schedule": never, "full": {"schedule": never}}, "compare": {"enabled": False}, "alerts": {"enabled": False}}))
    return str(f)


def worm_images():
    docs = yaml.safe_load_all(eik.sh("helm", "template", WORM_REL, str(WORM_CHART), "-n", BK, "-f", worm_values()))
    pods = [d["spec"]["jobTemplate"]["spec"]["template"]["spec"] for d in docs if d and d["kind"] == "CronJob"]
    return {c["image"] for p in pods for c in p.get("initContainers", []) + p["containers"]}


def worm(pw):
    """krateo-audit-worm's own seal and verify Jobs: the ServiceName their lines are stored under, with the annotation and without it."""
    print("--- krateo-audit-worm: the real seal and verify jobs", flush=True)
    eik.helm("install", WORM_REL, str(WORM_CHART), "-n", BK, "-f", worm_values())
    for annotated in (False, True):
        for kind, inner in WORM_LINES.items():
            name = f"worm-{kind}-{'annotated' if annotated else 'control'}"
            job = json.loads(kbk("create", "job", name, f"--from=cronjob/{WORM_SVC}-{kind}", "--dry-run=client", "-o", "json"))
            meta = job["spec"]["template"]["metadata"]
            check(meta["annotations"].get(ANN) == WORM_SVC and meta["labels"]["app.kubernetes.io/instance"] == WORM_REL,
                  f"{name}: the chart's pod template carries the annotation {WORM_SVC!r} and the instance label {WORM_REL!r}", str(meta))
            if not annotated:
                del meta["annotations"][ANN]
            kbk("apply", "-f", "-", input=json.dumps(job))
            state = job_end(name)
            if state != "succeeded":
                diagnose(name, pw)
            check(state == "succeeded", f"{name}: the job ends well", state or "no end in time")
            pods = [p["metadata"]["name"] for p in json.loads(kbk("get", "pods", "-l", f"job-name={name}", "-o", "json"))["items"]]
            q = ("SELECT DISTINCT ServiceName AS s FROM default.otel_logs WHERE ResourceAttributes['k8s.pod.name'] IN (" + ", ".join(f"'{p}'" for p in pods) + ") "
                 f"AND JSONExtractString(Body, 'attributes', 'service.name') = '{inner}'")
            got, end = [], time.time() + 240
            while pods and not got and time.time() < end:
                got = sorted(r["s"] for r in eik.ch_rows(q))
                if not got:
                    time.sleep(5)
            want = WORM_SVC if annotated else WORM_REL
            check(got == [want], (f"the {kind} pod's line is stored under ServiceName {want!r}, not the release name" if annotated
                                  else f"CONTROL without the annotation the {kind} pod's line is stored under the release name ({want})"), f"{got}, pods {pods}")


def main():
    keep = "--keep" in sys.argv
    eik.require_vendored(str(ROOT / "charts" / "otel-collector-daemonset"))
    # every image the Job's pod uses, read from what the chart renders (not written down a second time), and the test's own
    probe = next(d for d in render(REL) if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    chart_images = sorted({c["image"] for c in probe.get("initContainers", []) + probe["containers"]} | worm_images())
    print("images loaded into the cluster beforehand:", ", ".join([eik.IMG, eik.CH, eik.PY] + chart_images), flush=True)
    for i in [eik.IMG, eik.CH, eik.PY] + chart_images:
        pull(i)
    pw = secrets.token_hex(12)
    try:
        eik.sh("kind", "create", "cluster", "--name", eik.CLUSTER, "--kubeconfig", eik.KC, "--wait", "120s")
        for n, i in enumerate([eik.IMG, eik.CH, eik.PY] + chart_images):
            load(i, n)
        for n in (NS, BK):
            eik.sh("kubectl", "--kubeconfig", eik.KC, "--context", f"kind-{eik.CLUSTER}", "create", "ns", n)
        eik.kc("apply", "-f", "-", input=eik.infra(pw))
        eik.kc("rollout", "status", "deploy/ch", "--timeout=180s")
        # The collectors create no table (0.1.64): the chart's own schema Job makes them, as it does on a platform. otel_writer is this server's one user.
        rc_, log_ = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", eik.KC, "--context", f"kind-{eik.CLUSTER}", "-n", NS, "exec", "deploy/ch", "--"], ROOT, "otel_writer")
        check(rc_ == 0, f"the schema Job's script made the collector tables ({log_.strip()[-200:]})")
        eik.kc("rollout", "status", "deploy/export", "--timeout=180s")
        # the chart's own services: a ClickHouse Service by the short name the values use, the two Secrets
        kbk("apply", "-f", "-", input=yaml.safe_dump_all([
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "chcreds"}, "stringData": {"username": "otel_writer", "password": pw}},
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "s3keys"}, "stringData": {"accessKeyId": "k", "secretAccessKey": "s"}}]))
        eik.kc("apply", "-f", "-", input=yaml.safe_dump({"apiVersion": "v1", "kind": "Service", "metadata": {"name": "ch"},
                                                         "spec": {"selector": {"app": "ch"}, "ports": [{"port": 9000}]}}))
        agent = {"opentelemetry-collector": {"config": {"exportCollector": {
            "endpoint": f"krateo-otel-export.{NS}.svc:4317", "auditEndpoint": f"krateo-otel-export.{NS}.svc:4319"}}}}
        (eik.WORK / "agent.yaml").write_text(yaml.safe_dump(agent))
        eik.helm("install", eik.REL, str(ROOT / "charts/otel-collector-daemonset"), "-f", str(eik.WORK / "agent.yaml"))
        eik.kc("rollout", "status", f"ds/{eik.REL}-opentelemetry-collector-agent", "--timeout=240s")

        # what the chart renders for the two releases (alerting on: the where texts; the Alert CRD is not installed, so these are not applied)
        docs = render(REL, alerting={"enabled": True, "maxAge": "2h"})
        alerts = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Alert"}
        failed, stale = alerts["krateo-store-backup-audit-failed"], alerts["krateo-store-backup-audit-stale"]
        cron = next(d for d in docs if d["kind"] == "CronJob")
        meta = cron["spec"]["jobTemplate"]["spec"]["template"]["metadata"]
        check(meta["annotations"].get(ANN) == SVC and meta["labels"]["app.kubernetes.io/instance"] == REL,
              f"the rendered pod template of release {REL} carries the annotation {SVC!r} and the instance label {REL!r}", str(meta))
        check(failed["spec"]["threshold"] == 1 and failed["spec"]["thresholdType"] == "above", "failed is above 1")

        # ---- CONTROL: the release's labels, no annotation
        print("--- control: no annotation", flush=True)
        ctl = render(REL_CONTROL)
        cmeta = next(d for d in ctl if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["metadata"]
        eik.kc("apply", "-f", "-", ns=BK, input=yaml.safe_dump(printer_pod("control-failed", cmeta, line("failed"), False)))
        names = wait_names("failed", lambda g: bool(g))
        check(names == [REL_CONTROL], f"CONTROL without the annotation the stored ServiceName is the release name with its ending ({REL_CONTROL})", str(names))
        fire, n = fires(failed)
        check(not fire, "CONTROL ... and the failed alert does NOT find the line (this is the fault)", f"count {n}")
        kbk("delete", "pod", "control-failed", "--wait=false")

        # ---- 1. the real Job fails by itself
        print("--- the real job against a store that does not exist", flush=True)
        eik.helm("install", REL, str(CHART), "-n", BK, "-f", str(eik.WORK / f"values-{REL}.yaml"), "--set", "alerting.enabled=false")
        kbk("create", "job", "first", f"--from=cronjob/{cron['metadata']['name']}")
        state = job_end("first")
        if not state or os.environ.get("SHOW_DIAG"):   # SHOW_DIAG=1 prints it for a Job that did end too, to see its form
            diagnose("first", pw)
        check(state == "failed", "the job of the set fails by itself (its store does not exist)", state or "no end within 420 s")
        names = wait_names("failed", lambda g: SVC in g)
        check(SVC in names and REL not in names, f"the job's failed run line is stored under ServiceName {SVC!r}, not the release name", str(names))
        fire, n = fires(failed)
        check(fire, "the failed alert FIRES on it (HyperDX's rule: count >= 1)", f"count {n}")

        # ---- 2. a success after it
        print("--- a success line of the same set, from a pod with the same labels and annotation", flush=True)
        time.sleep(2)
        eik.kc("apply", "-f", "-", ns=BK, input=yaml.safe_dump(printer_pod("success", meta, line("success"), True)))
        end = time.time() + 240
        seen = []
        while time.time() < end:
            seen = eik.ch_rows("SELECT DISTINCT ServiceName AS s FROM default.otel_logs WHERE position(Body, '\"result\":\"success\"') > 0 AND position(Body, 'krateo.backup.run') > 0")
            if any(r["s"] == SVC for r in seen):
                break
            time.sleep(5)
        check(any(r["s"] == SVC for r in seen), "the success line is stored under the same ServiceName", str(seen))
        fire, n = fires(failed)
        check(not fire, "failed clears once a later success exists", f"count {n}")
        fire, n = fires(stale)
        check(not fire and n > 0, "stale is quiet (a success within maxAge)", f"count {n}")

        # ---- 3. the same question for krateo-audit-worm
        worm(pw)
    finally:
        if not keep:
            eik.sh("kind", "delete", "cluster", "--name", eik.CLUSTER, "--kubeconfig", eik.KC, check=False)
            subprocess.run(["rm", "-rf", str(eik.WORK)])
    print(f"{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
