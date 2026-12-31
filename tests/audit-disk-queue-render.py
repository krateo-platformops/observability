#!/usr/bin/env python3
"""The audit collector's queue on disk (otel-collector-daemonset 0.1.65): what the render must say. On `helm template` output (no cluster):
  1. OFF (the default, and auditCollector.enabled alone): the workload is the Deployment, no claim, no file_storage, no storage key, no headless Service.
  2. ON: the SAME Service name and ports (<release>-audit, 4317 and 4318), plus a headless one; a StatefulSet with a claim `queue` of the size asked,
     fsGroup 10001, the root file system read-only, no hostPath; every ClickHouse exporter has a byte queue that REFUSES when full, batches, and keeps it on
     file_storage; the extension is in service.extensions; its directory is 0700, fsync is on and recreate is off (a damaged file stops the start, never a silent empty queue), max_size is above the queue.
  3. The refusals: a volume too small for the queues, a queue below the schema's minimum (above the batch size), a size that is not Mi/Gi/Ti.
  4. CONTROL: with the disk queue on, a ClickHouse exporter without `storage` would be found by the same check (it is applied to a copy with the key removed).
Run: python3 tests/audit-disk-queue-render.py [repo-root]    Needs helm and PyYAML."""
import copy
import pathlib
import subprocess
import sys

import yaml

CH = "charts/otel-collector-daemonset"
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def render(root, *sets):
    args = ["helm", "template", "x", str(root / CH), "-n", "krateo-system", "--set", "auditCollector.enabled=true"]
    for s in sets:
        args += ["--set", s]
    return subprocess.run(args, capture_output=True, text=True)


def docs(r):
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def audit(ds):
    return {(d["kind"], d["metadata"]["name"]): d for d in ds if d["metadata"]["name"].startswith("x-audit") or d["metadata"]["name"] == "x-otel-collector-daemonset-audit"}


def relay(ds):
    cm = [d for d in ds if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-audit")][0]
    return yaml.safe_load(cm["data"]["relay"])


def ch_exporters(cfg):
    return {k: v for k, v in cfg["exporters"].items() if k == "clickhouse" or k.startswith("clickhouse/")}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    off = render(root)
    check(off.returncode == 0, "off: renders")
    od = docs(off)
    kinds = sorted((d["kind"], d["metadata"]["name"]) for d in od if d["metadata"]["name"].endswith("-audit") or d["metadata"]["name"].endswith("-audit-headless"))
    wl = [d for d in od if d["kind"] in ("Deployment", "StatefulSet") and d["metadata"]["name"].endswith("-audit")]
    check(len(wl) == 1 and wl[0]["kind"] == "Deployment", "off: the workload is the Deployment")
    check(not any(d["kind"] == "StatefulSet" for d in od), "off: no StatefulSet")
    check("volumeClaimTemplates" not in wl[0]["spec"] and not any("headless" in n for _, n in kinds), "off: no claim, no headless Service")
    rc = relay(od)
    check("file_storage" not in rc.get("extensions", {}) and all("storage" not in (e.get("sending_queue") or {}) for e in ch_exporters(rc).values()),
          "off: no file_storage, no exporter queue on storage")
    pod = wl[0]["spec"]["template"]["spec"]
    check("securityContext" not in pod and all(v.get("name") in ("config", "clickhouse-ca") for v in pod["volumes"]), "off: no pod securityContext, only the config volume and the optional CA volume (no queue volume)")

    on = render(root, "auditCollector.queue.disk.enabled=true")
    check(on.returncode == 0, "on: renders" + ("" if on.returncode == 0 else " " + on.stderr[-300:]))
    nd = docs(on)
    svc = [d for d in nd if d["kind"] == "Service" and d["metadata"]["name"].endswith("-audit")]
    check(len(svc) == 1 and svc[0]["metadata"]["name"] == [d for d in od if d["kind"] == "Service" and d["metadata"]["name"].endswith("-audit")][0]["metadata"]["name"]
          and svc[0]["spec"] == [d for d in od if d["kind"] == "Service" and d["metadata"]["name"].endswith("-audit")][0]["spec"],
          "on: the Service keeps its name, ports and selector, byte for byte")
    head = [d for d in nd if d["kind"] == "Service" and d["metadata"]["name"].endswith("-audit-headless")]
    check(len(head) == 1 and head[0]["spec"]["clusterIP"] == "None" and head[0]["spec"]["selector"] == svc[0]["spec"]["selector"], "on: a headless Service with the same selector")
    sts = [d for d in nd if d["kind"] == "StatefulSet"]
    check(len(sts) == 1 and not any(d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-audit") for d in nd), "on: a StatefulSet and no audit Deployment")
    sp = sts[0]["spec"]
    check(sp["serviceName"].endswith("-audit-headless") and sp["podManagementPolicy"] == "Parallel", "on: serviceName and Parallel start")
    claim = sp["volumeClaimTemplates"][0]
    check(claim["metadata"]["name"] == "queue" and claim["spec"]["resources"]["requests"]["storage"] == "20Gi" and claim["spec"]["accessModes"] == ["ReadWriteOnce"],
          "on: one claim `queue`, 20Gi, ReadWriteOnce")
    pod = sp["template"]["spec"]
    c = pod["containers"][0]
    check(pod["securityContext"]["fsGroup"] == 10001 and c["securityContext"]["readOnlyRootFilesystem"] is True and c["securityContext"]["runAsUser"] == 10001
          and c["securityContext"]["runAsNonRoot"] is True, "on: fsGroup 10001, own user, read-only root file system")
    check(not any("hostPath" in v for v in pod["volumes"]), "on: no hostPath")
    check(any(m["name"] == "queue" and m["mountPath"] == "/var/lib/otelcol" and not m.get("readOnly") for m in c["volumeMounts"]), "on: the claim is mounted at /var/lib/otelcol")
    cfg = relay(nd)
    ex = ch_exporters(cfg)
    check(len(ex) >= 2, f"on: the audit pod has ClickHouse exporters ({', '.join(sorted(ex))})")
    fs = cfg["extensions"]["file_storage"]
    check("file_storage" in cfg["service"]["extensions"] and "health_check" in cfg["service"]["extensions"], "on: file_storage is in service.extensions")
    check(fs["directory"].startswith("/var/lib/otelcol/") and fs["directory_permissions"] == "0700" and fs["recreate"] is False and fs["fsync"] is True
          and fs["create_directory"] is True and fs["compaction"]["directory"].startswith("/var/lib/otelcol/"), "on: directory 0700 on the volume, no recreate, fsync, compaction on the volume")
    for name, e in sorted(ex.items()):
        q = e["sending_queue"]
        b = q["batch"]
        check(q["storage"] == "file_storage" and q["sizer"] == "bytes" and q["block_on_overflow"] is False and q["enabled"] is True
              and int(b["max_size"]) < int(q["queue_size"]) < int(fs["max_size"]), f"on: {name}: queue on file_storage, bytes, refuses when full, batch < queue < file max_size")
    vol = 20 * 1024 ** 3
    check(3 * len(ex) * int(fs["max_size"]) <= vol, f"on: 3 x {len(ex)} files x max_size {fs['max_size']} fits the 20Gi volume")
    # CONTROL: the per-exporter check would see a missing storage key
    bad = copy.deepcopy(ex)
    next(iter(bad.values()))["sending_queue"].pop("storage")
    check(not all(e["sending_queue"].get("storage") == "file_storage" for e in bad.values()), "control: an exporter without storage is found by the same check")

    for what, sets, needle in (
        ("a volume too small for the queues", ["auditCollector.queue.disk.enabled=true", "auditCollector.queue.disk.size=2Gi"], "more than the volume"),
        ("a size that is not Mi, Gi or Ti", ["auditCollector.queue.disk.enabled=true", "auditCollector.queue.disk.size=10G"], "size"),
    ):
        r = render(root, *sets)
        check(r.returncode != 0 and needle in r.stderr, f"refused: {what}")
    r = render(root, "auditCollector.queue.disk.enabled=true", "auditCollector.queue.disk.queueBytes=1048576")
    check(r.returncode != 0, "refused: queueBytes below the schema's minimum (32 MiB), which keeps it above the 10 MiB batch max_size")
    # compaction thresholds follow the file's size; the collector refuses to start when the rebound threshold is above max_size
    def thresholds(*extra):
        r = render(root, "auditCollector.queue.disk.enabled=true", *extra)
        check(r.returncode == 0, f"renders: {extra}")
        f = relay(docs(r))["extensions"]["file_storage"]
        return int(f["max_size"]) // 1048576, f["compaction"]["rebound_needed_threshold_mib"], f["compaction"]["rebound_trigger_threshold_mib"]
    mx, need, trig = thresholds()
    check((need, trig) == (100, 10) and need <= mx and mx == 1536, f"default 512 MiB queue, file 3 x = 1536 MiB: thresholds 100/10 MiB inside the {mx} MiB file")
    mx, need, trig = thresholds("auditCollector.queue.disk.queueBytes=419430400")
    check((need, trig) == (100, 10) and need <= mx, f"400 MiB queue (file 1200 MiB): thresholds {need}/{trig} MiB inside the {mx} MiB file")
    mx, need, trig = thresholds("auditCollector.queue.disk.queueBytes=33554432")
    check((need, trig) == (9, 1) and need <= mx, f"32 MiB queue (the schema's limit): thresholds {need}/{trig} MiB inside the {mx} MiB file")
    r = render(root, "auditCollector.queue.disk.enabled=true", "auditCollector.queue.disk.queueBytes=33554431")
    check(r.returncode != 0, "refused: one byte below the limit")
    # MEMORY: the limit, GOMEMLIMIT and the limiter's interval, with the queue in memory (auditCollector.resources, auditCollector.memory; 0.1.73) and on disk (queue.disk.memory; 0.1.65).
    def pod(ds):
        w = [d for d in ds if d["kind"] in ("Deployment", "StatefulSet") and d["metadata"]["name"].endswith("-audit")][0]
        c = w["spec"]["template"]["spec"]["containers"][0]
        return c["resources"]["limits"]["memory"], [e["value"] for e in c["env"] if e["name"] == "GOMEMLIMIT"], relay(ds)["processors"]["memory_limiter"]["check_interval"]
    check(pod(od) == ("1Gi", ["800MiB"], "100ms"), f"memory OFF: limit 1Gi, GOMEMLIMIT 800MiB, limiter 100ms ({pod(od)})")
    agents = [d for d in od if d["kind"] == "ConfigMap" and "agent" in d["metadata"]["name"] and "relay" in d["data"]]
    check(len(agents) == 1 and yaml.safe_load(agents[0]["data"]["relay"])["processors"]["memory_limiter"]["check_interval"] == "1s", "the node agents' own limiter is not changed by it")
    for sets, want, label in (
        (("auditCollector.resources.limits.memory=2Gi", "auditCollector.memory.goMemLimit=1600MiB", "auditCollector.memory.limiterCheckInterval=250ms"), ("2Gi", ["1600MiB"], "250ms"), "values changed"),
        (("auditCollector.resources.limits.memory=512Mi", "auditCollector.memory.goMemLimit=", "auditCollector.memory.limiterCheckInterval=1s"), ("512Mi", [], "1s"), "no GOMEMLIMIT"),
        (("auditCollector.resources.limits.memory=1073741824",), (1073741824, ["800MiB"], "100ms"), "a limit as a plain number of bytes"),
        (("auditCollector.resources.limits.memory=0.8Gi",), ("0.8Gi", ["800MiB"], "100ms"), "819.2 MiB, just above GOMEMLIMIT"),
    ):
        r = render(root, *sets)
        got = pod(docs(r)) if r.returncode == 0 else r.stderr[-200:]
        check(got == want, f"memory OFF, {label}: {want} ({got})")
    disk_on = "auditCollector.queue.disk.enabled=true"
    for sets, needle, label in (
        (("auditCollector.resources.limits.memory=512Mi",), "auditCollector.memory.goMemLimit", "queue in memory, GOMEMLIMIT above the limit"),
        (("auditCollector.resources.limits.memory=800Mi",), "auditCollector.memory.goMemLimit", "queue in memory, GOMEMLIMIT equal to the limit"),
        (("auditCollector.resources.limits.memory=838860800",), "auditCollector.memory.goMemLimit", "the same limit as a plain number of bytes"),
        ((disk_on, "auditCollector.queue.disk.memory.limit=512Mi"), "auditCollector.queue.disk.memory.goMemLimit", "queue on disk, GOMEMLIMIT above the limit"),
    ):
        r = render(root, *sets)
        check(r.returncode != 0 and "must be below" in r.stderr and needle in r.stderr, f"refused: {label}")
    r = render(root, "auditCollector.resources.limits.memory=1e9x")
    check(r.returncode != 0 and "can't be compared" in r.stderr, "refused: a limit that can't be read")
    on = render(root, "auditCollector.queue.disk.enabled=true")
    check(on.returncode == 0 and pod(docs(on)) == ("1Gi", ["800MiB"], "100ms"), f"memory ON: limit 1Gi, GOMEMLIMIT 800MiB, limiter 100ms ({pod(docs(on)) if on.returncode == 0 else on.stderr[-200:]})")
    on2 = render(root, "auditCollector.queue.disk.enabled=true", "auditCollector.queue.disk.memory.limit=2Gi", "auditCollector.queue.disk.memory.goMemLimit=", "auditCollector.queue.disk.memory.limiterCheckInterval=250ms")
    check(on2.returncode == 0 and pod(docs(on2)) == ("2Gi", [], "250ms"), f"memory ON, values changed: limit 2Gi, no GOMEMLIMIT, limiter 250ms ({pod(docs(on2)) if on2.returncode == 0 else on2.stderr[-200:]})")
    # A person who sets auditCollector.resources without limits (or none at all) still gets the memory limit when the queue is on disk, and nothing when it is off.
    for sets, label in ((("auditCollector.resources.limits=null",), "resources without limits"), (("auditCollector.resources=null",), "no resources")):
        r1 = render(root, "auditCollector.queue.disk.enabled=true", *sets)
        got = pod(docs(r1)) if r1.returncode == 0 else r1.stderr[-200:]
        check(r1.returncode == 0 and got == ("1Gi", ["800MiB"], "100ms"), f"memory ON, {label}: limit 1Gi, GOMEMLIMIT 800MiB, limiter 100ms ({got})")
        r0 = render(root, *sets)
        w0 = [d for d in docs(r0) if d["kind"] in ("Deployment", "StatefulSet") and d["metadata"]["name"].endswith("-audit")][0] if r0.returncode == 0 else None
        c0 = w0["spec"]["template"]["spec"]["containers"][0] if w0 else {}
        check(r0.returncode == 0 and "memory" not in (c0.get("resources") or {}).get("limits", {}) and not [e for e in c0.get("env", []) if e["name"] == "GOMEMLIMIT"], f"memory OFF, {label}: no limit added, no GOMEMLIMIT")
    sys.exit(1 if failures else 0)


main()
