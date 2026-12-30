#!/usr/bin/env python3
"""otel-collector-export with the queue on disk (delivery.queueStorage), run as rendered, counted id by id at a stand-in receiver.

The StatefulSet the chart renders is started as containers: first its init container (queue-file-check), then the collector, with the rendered images,
commands, user, read-only root and mounts, and a volume that outlives the container. The Deployment of the same chart with the option off is the control.
Every sent record has an id of its own (service.name), one telemetrygen call each; the stand-ins are those of tests/export-docker.py (TLS, header, mTLS).
Delivery is at least once: a record delivered twice is printed, not judged; a missing one is.

  restart   the destination is away, records come in, the collector is stopped (as Kubernetes stops it) and a new one starts on the same volume, the
            destination comes back: 0 missing. Control: the same with the queue in memory misses records. Logs, metrics, traces and audit records
  kill      the same with SIGKILL, after the batch step's 5 s. Control as above
  content   what the queue's files hold is what may leave: a word of a namespace outside the scope, a word in a field that `fields` does not list, and
            the credential are not in them; an allowed word is. Control: with a scope and fields that let them through, both words are found
  full      the queue reaches queueBytes: the senders get no error, and sent = delivered + otelcol_exporter_enqueue_failed_log_records, exactly
  diskfull  the volume itself is full (an ext4 file system of its own): the same count holds and the collector goes on. A new pod waits, says so in one
            line and starts when there is room: everything accepted is delivered. Without that wait a starting collector drops batches uncounted
  damage    the queue file is damaged while the collector is down, in six ways: it starts again, says so in one line, keeps the damaged file aside and
            delivers new records. Control: without the init container five of the six do not start; the sixth is the collector's own `recreate`.
            A file that cannot be read is left alone, and one that another process holds open is not moved until it is free
  back      disk -> memory -> disk: what waited on the volume is not delivered by the memory variant, and is after the switch back

Run: python3 tests/export-queue-storage-docker.py [repo-root]     ONLY=restart,damage picks scenarios. Needs docker, helm, openssl, PyYAML; diskfull
needs sudo without a password (it mounts a file system). Exit 0 = every check passed."""
import collections
import concurrent.futures
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time

import yaml
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
from free_ports import free_port  # noqa: E402
spec = importlib.util.spec_from_file_location("export_docker", HERE / "export-docker.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
docker, send, wait_for, total = base.docker, base.send, base.wait_for, base.total


def check(ok, what):
    return base.check(bool(ok), what)


SHELL_IMAGE = "quay.io/kiwigrid/k8s-sidecar:2.10.1"  # the image of the chart's file check; here it also handles the volumes
ONLY = [s for s in os.environ.get("ONLY", "").split(",") if s]
ALL = ["restart", "kill", "content", "full", "diskfull", "damage", "back"]
BATCH_WAIT = 8        # the batch step holds a record for at most 5 s
QUEUE = "/var/lib/otelcol/queue"
LOGFILE = "exporter_otlp_http_primary_logs"
BIG = "x" * 90000     # one record of about 90 KB


def values(disk, queue_bytes=8388608, **kw):
    v = {"destinations": base.destinations(), "scope": {"namespaces": ["team-a"]},
         "delivery": {"retryInitialInterval": "1s", "retryMaxInterval": "2s", "retryMaxElapsedTime": "0s"}}
    if disk:
        v["delivery"]["queueStorage"] = {"enabled": True, "size": "1Gi", "queueBytes": queue_bytes}
    v.update(kw)
    return v


class Pod:
    """One pod of the rendered workload: start() runs the init containers and the collector, stop() ends it; the volume stays."""

    def __init__(self, ctx, vals, name, store=None):
        self.ctx, self.name, self.store = ctx, f"{ctx['net']}-{name}", store
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(vals, f)
        r = base.run("helm", "template", "export-test", str(ctx["root"] / base.CHART), "-n", base.NAMESPACE, "-f", f.name, check_rc=False)
        os.unlink(f.name)
        if r.returncode:
            raise SystemExit("FAIL render: " + r.stderr[-800:])
        docs = [d for d in yaml.safe_load_all(r.stdout) if d]
        cm = next(d for d in docs if d["kind"] == "ConfigMap")
        self.work = next(d for d in docs if d["kind"] in ("Deployment", "StatefulSet"))
        self.kind = self.work["kind"]
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix=f"{name}-", dir=ctx["work"]))
        os.chmod(self.dir, 0o755)
        (self.dir / "conf").mkdir(mode=0o755)
        pod = self.work["spec"]["template"]["spec"]
        for item in next(v for v in pod["volumes"] if v["name"] == "config")["configMap"]["items"]:
            (self.dir / "conf" / item["path"]).write_text(cm["data"][item["key"]])
            os.chmod(self.dir / "conf" / item["path"], 0o644)
        self.metrics_port, self.health_port = free_port(), free_port()
        ctx["created"].append(self)

    def args(self, c):
        pod, secrets = self.work["spec"]["template"]["spec"], self.ctx["secrets"]
        sc = pod["securityContext"]
        out = ["--read-only", "--user", f"{sc['runAsUser']}:{sc['runAsGroup']}", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        for e in c.get("env", []):
            ref = (e.get("valueFrom") or {}).get("secretKeyRef")
            fixed = {"MY_POD_IP": "0.0.0.0", "OTEL_K8S_NAMESPACE": base.NAMESPACE, "OTEL_K8S_POD_NAME": "export-test"}
            out += ["-e", f"{e['name']}={secrets[ref['name']][ref['key']].decode() if ref else e['value'] if 'value' in e else fixed[e['name']]}"]
        vols = {v["name"]: v for v in pod["volumes"]}
        for m in c["volumeMounts"]:
            v = vols.get(m["name"])
            if m["name"] == "config":
                out += ["-v", f"{self.dir / 'conf'}:{m['mountPath']}:ro"]
            elif v is None:  # the volume claim
                out += ["-v", f"{self.store}:{m['mountPath']}"]
            else:
                for item in v["secret"]["items"]:
                    f = self.dir / f"{m['name']}-{item['path']}"
                    f.write_bytes(secrets[v["secret"]["secretName"]][item["key"]])
                    os.chmod(f, 0o644)
                    out += ["-v", f"{f}:{m['mountPath']}/{item['path']}:ro"]
        return out

    def init(self):
        """Runs the init containers; False when one fails. Their output is kept in self.init_out."""
        for c in self.work["spec"]["template"]["spec"].get("initContainers", []):
            r = docker("run", "--rm", *self.args(c), "--entrypoint", c["command"][0], c["image"], *c["command"][1:], check_rc=False)
            self.init_out += r.stdout + r.stderr
            if r.returncode:
                print(f"      init container {c['name']} ended with {r.returncode}: {r.stderr[-300:]}")
                return False
        return True

    def start(self, init=True, seconds=60):
        """True when the collector became ready."""
        self.init_out = ""
        if init and not self.init():
            return False
        c = self.work["spec"]["template"]["spec"]["containers"][0]
        docker("run", "-d", "--name", self.name, "--network", self.ctx["net"], "--network-alias", "krateo-otel-export",
               "-p", f"127.0.0.1:{self.metrics_port}:8888", "-p", f"127.0.0.1:{self.health_port}:13133", *self.args(c), c["image"], *c["args"])

        def ready():
            try:
                import urllib.request
                with urllib.request.urlopen(f"http://127.0.0.1:{self.health_port}/", timeout=2) as r:
                    return r.status == 200
            except Exception:
                return False
        return wait_for(lambda: ready() or not self.running(), seconds) and ready()

    def running(self):
        return docker("inspect", "-f", "{{.State.Running}}", self.name, check_rc=False).stdout.strip() == "true"

    metrics = base.Export.metrics

    def logs(self):
        r = docker("logs", self.name, check_rc=False)
        return r.stdout + r.stderr

    def end(self, kill=False):
        docker("kill", self.name, check_rc=False) if kill else docker("stop", "-t", "60", self.name, check_rc=False)
        docker("rm", "-f", self.name, check_rc=False)

    def stop(self):
        docker("rm", "-f", self.name, check_rc=False)


def volume(ctx, name):
    """A volume as the kubelet hands it to the pod: group 10001 may write (fsGroup)."""
    v = f"{ctx['net']}-{name}"
    docker("volume", "create", v)
    ctx["volumes"].append(v)
    box(v, "chgrp 10001 /q && chmod 2775 /q")
    return v


def box(store, script):
    """A shell on the volume, as root, mounted at /q."""
    r = docker("run", "--rm", "--user", "0", "-v", f"{store}:/q", "--entrypoint", "sh", SHELL_IMAGE, "-c", script, check_rc=False)
    if r.returncode:
        raise SystemExit(f"FAIL on the volume: {script[:80]}: {(r.stdout + r.stderr)[-300:]}")
    return r.stdout


def counts(standins):
    """{id: how many records arrived} over all signals."""
    got = collections.Counter()
    for s in standins:
        f = s.out / "received.json"
        raw = f.read_bytes() if f.exists() else b""
        for line in raw[: raw.rfind(b"\n") + 1].decode().splitlines():
            doc = json.loads(line) if line.strip() else {}
            for key, scope, recs in (("resourceLogs", "scopeLogs", "logRecords"), ("resourceMetrics", "scopeMetrics", "metrics"),
                                     ("resourceSpans", "scopeSpans", "spans")):
                for r in doc.get(key, []):
                    for a in r["resource"]["attributes"]:
                        if a["key"] == "service.name":
                            got[a["value"]["stringValue"]] += sum(len(x.get(recs, [])) for x in r.get(scope, []))
    return got


def feed(ctx, label, n, signals=("logs", "metrics", "traces", "audit")):
    """n records per signal, each with its own id, all of them accepted. Returns the ids."""
    jobs = [(s, f"{label}-{s}-{i}") for s in signals for i in range(n)]
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        res = list(pool.map(lambda j: base_send(ctx, j[0], j[1]), jobs))
    bad = [j[1] for j, (rc, _) in zip(jobs, res) if rc]
    check(not bad, f"{label}: all {len(jobs)} records were accepted" + (f" (NOT: {bad[:4]})" if bad else ""))
    return [j[1] for j in jobs]


def base_send(ctx, signal, ident, ns="team-a", **kw):
    if signal == "audit":
        return send(ctx["net"], "logs", 4319, ident, ns, audit_shape=True, count=1, **kw)
    return send(ctx["net"], signal, 4317, ident, ns, count=1, **kw)


class Destination:
    """Both stand-ins, switched off and on together. Their files start anew at every start, so what arrived is added up here."""

    def __init__(self, ctx):
        self.ctx, self.seen = ctx, collections.Counter()
        self.parts = [base.StandIn(ctx["net"], ctx["work"], ctx["pki"], ctx["token"], k) for k in ("http", "grpc")]
        ctx["created"] += self.parts

    def on(self):
        for s in self.parts:
            f = s.out / "received.json"
            if f.exists():
                self.seen += counts([s])
                docker("run", "--rm", "--user", "0", "-v", f"{s.out}:/o", "--entrypoint", "rm", SHELL_IMAGE, "-f", "/o/received.json")
            s.start(self.ctx["image"])
        time.sleep(3)

    def off(self):
        for s in self.parts:
            docker("stop", "-t", "10", s.name, check_rc=False)
            s.stop()

    def arrived(self):
        return self.seen + counts(self.parts)


def outage(ctx, dest, pod, label, kill, n=8):
    """The destination is away, records come in, the pod is replaced, the destination comes back. Returns (ids, missing, doubles)."""
    check(pod.start(), f"{label}: the collector ({pod.kind}) is ready")
    first = feed(ctx, f"{label}-before", 1)
    check(wait_for(lambda: all(dest.arrived()[i] for i in first), 60), f"{label}: with the destination there, everything arrives (control)")
    dest.off()
    ids = feed(ctx, f"{label}-away", n)
    time.sleep(BATCH_WAIT)
    check(not any(dest.arrived()[i] for i in ids), f"{label}: none of them has arrived before the collector is replaced")
    pod.end(kill=kill)
    check(pod.start(), f"{label}: the new collector is ready while the destination is still away")
    dest.on()
    wait_for(lambda: all(dest.arrived()[i] for i in ids), 60 if pod.kind == "StatefulSet" else 25)
    got = dest.arrived()
    last = feed(ctx, f"{label}-after", 1)
    check(wait_for(lambda: all(dest.arrived()[i] for i in last), 60), f"{label}: records sent afterwards arrive (control)")
    pod.end()
    return ids, [i for i in ids if got[i] < (2 if "-traces-" in i else 1)], sum(  # a trace is two spans
        got[i] - 1 for i in ids if got[i] > 1 and "-traces-" not in i)  # one trace is more than one span


def restart(ctx, dest, kill=False):
    label = "kill" if kill else "restart"
    for disk in (True, False):
        name = f"{label}-{'disk' if disk else 'memory'}"
        pod = Pod(ctx, values(disk), name, volume(ctx, name) if disk else None)
        ids, missing, doubles = outage(ctx, dest, pod, name, kill)
        if disk:
            check(not missing, f"{name}: sent {len(ids)}, missing {len(missing)}, delivered twice {doubles}" + (f" ({missing[:5]})" if missing else ""))
            check(not pod.init_out.strip(), "and the file check left the good files alone" + (f": {pod.init_out[:200]}" if pod.init_out.strip() else ""))
        else:
            check(missing, f"{name} (control): sent {len(ids)}, missing {len(missing)}")


def content(ctx, dest):
    dest.off()
    words = {"ALLOWEDWORD": 1, "OUTSIDEWORD": 0, "REMOVEDWORD": 0}
    for name, vals, want in (
            ("content", values(True, fields={"logs": {"body": True, "resourceAttributes": ["service.name"]}}), words),
            ("content-control", values(True, scope={"namespaces": ["team-a", "team-b"]}), dict.fromkeys(words, 1))):
        vol = volume(ctx, name)
        pod = Pod(ctx, vals, name, vol)
        check(pod.start(), f"{name}: the collector is ready")
        sent = [base_send(ctx, "logs", f"{name}-in", extra=("--body", "ALLOWEDWORD", "--telemetry-attributes", 'note="REMOVEDWORD"')),
                base_send(ctx, "logs", f"{name}-out", ns="team-b", extra=("--body", "OUTSIDEWORD"))]
        check(all(rc == 0 for rc, _ in sent), f"{name}: both records were accepted")
        time.sleep(BATCH_WAIT)
        pod.end()
        for w, yes in want.items():
            n = int(box(vol, f"cat /q/queue/* | grep -c {w} || true").strip() or 0)
            check(bool(n) == bool(yes), f"{name}: {w} is {'in' if n else 'not in'} the queue's files")
        n = int(box(vol, f"cat /q/queue/* | grep -c {ctx['token']} || true").strip() or 0)
        check(n == 0, f"{name}: the destination's credential is not in the queue's files")
    dest.on()


def big(ctx, label, n, each=10):
    """n batches of `each` large records, one batch at a time (each in its own request to the queue). Returns {id: records}."""
    ids, slow = {}, 0
    for i in range(n):
        rc, t = send(ctx["net"], "logs", 4317, f"{label}-{i}", "team-a", count=each, extra=("--body", BIG))
        ids[f"{label}-{i}"] = each if rc == 0 else 0
        slow = max(slow, t)
        time.sleep(6)
    check(all(ids.values()), f"{label}: the sender got no error in {n} sends of {each} records (slowest {slow:.1f} s)")
    return ids


def balance(label, ids, dest, failed):
    want = sum(ids.values())
    wait_for(lambda: sum(min(dest.arrived()[i], ids[i]) for i in ids) + failed >= want, 60)
    got = sum(min(dest.arrived()[i], ids[i]) for i in ids)
    check(failed > 0, f"{label}: records were dropped at the queue and counted ({failed:.0f})")
    check(got > 0 and got + failed == want, f"{label}: sent {want} = delivered {got} + counted as dropped {failed:.0f}")


def full(ctx, dest):
    pod = Pod(ctx, values(True, queue_bytes=4194304), "full", volume(ctx, "full"))
    check(pod.start(), "full: the collector is ready")
    dest.off()
    ids = big(ctx, "full", 8)
    m = pod.metrics()
    size = {k: v for k, v in m.items() if k.startswith("otelcol_exporter_queue_size{") and "primary" in k}
    check(max(size.values()) <= 4194304, f"full: the queue stays within its limit ({max(size.values()):.0f} of 4194304 bytes)")
    dest.on()
    balance("full", ids, dest, total(m, "otelcol_exporter_enqueue_failed_log_records"))
    pod.end()


def diskfull(ctx, dest):
    img, mnt = ctx["work"] / "disk.img", ctx["work"] / "disk"
    mnt.mkdir()
    for cmd in (["truncate", "-s", "64M", str(img)], ["sudo", "-n", "mkfs.ext4", "-q", "-m", "0", str(img)], ["sudo", "-n", "mount", "-o", "loop", str(img), str(mnt)]):
        base.run(*cmd)
    ctx["mounts"].append(mnt)
    box(mnt, "chgrp 10001 /q && chmod 2775 /q")
    pod = Pod(ctx, values(True), "diskfull", mnt)
    check(pod.start(), "diskfull: the collector is ready")
    dest.off()
    ids = big(ctx, "diskfull-room", 2)
    box(mnt, "dd if=/dev/zero of=/q/filler bs=64k 2>/dev/null; dd if=/dev/zero of=/q/filler2 bs=1k 2>/dev/null; sync; true")
    left = box(mnt, "df -k /q | tail -1 | awk '{print $4}'").strip()
    check(int(left) < 64, f"diskfull: the volume is full ({left} KiB left)")
    ids.update(big(ctx, "diskfull-none", 4))  # with the two above less than queueBytes: only the disk can refuse them
    failed = total(pod.metrics(), "otelcol_exporter_enqueue_failed_log_records")
    check(pod.running(), "diskfull: the collector is still running")
    pod.end()
    up = []
    waiting = threading.Thread(target=lambda: up.append(pod.start()))
    waiting.start()
    time.sleep(25)
    check(waiting.is_alive() and not pod.running(), "diskfull: a new pod does not start its collector while the volume is full")
    box(mnt, "rm -f /q/filler /q/filler2")
    waiting.join(90)
    check(up == [True], "diskfull: it starts by itself when there is room")
    check(pod.init_out.count("queue volume is full, the collector starts when there is room") == 1 and "moved aside" not in pod.init_out,
          f"diskfull: one line says why it waited ({pod.init_out.strip()[:200]})")
    dest.on()
    balance("diskfull", ids, dest, failed)
    last = feed(ctx, "diskfull-after", 1)
    check(wait_for(lambda: all(dest.arrived()[i] for i in last), 60), "diskfull: with room again, new records arrive")
    pod.end()


# in every page of records with two entries or more: the first key no longer comes before the second
ORDER = """import struct, sys
f = open(sys.argv[1], "r+b"); b = f.read(); n = 0
for p in range(0, len(b), 4096):
    number, kind, count, _ = struct.unpack_from("<QHHI", b, p)
    if number == p // 4096 and number and kind == 2 and count > 1:
        f.seek(p + 16 + struct.unpack_from("<I", b, p + 20)[0]); f.write(bytes([255])); n += 1
sys.exit(not n)"""

DAMAGE = {  # name: (what is done to the file, "check" = the init container moves it aside, "collector" = the collector does)
    "header": ("dd if=/dev/zero of=$f bs=4096 count=2 conv=notrunc", "check"),
    "short": ("truncate -s 163840 $f", "check"),
    "garbage": ("dd if=/dev/urandom of=$f bs=4096 count=$(($(wc -c < $f) / 4096)) conv=notrunc", "check"),
    "pages": ("dd if=/dev/urandom of=$f bs=4096 seek=2 count=$(($(wc -c < $f) / 4096 - 2)) conv=notrunc", "check"),
    "zerotail": ("dd if=/dev/zero of=$f bs=4096 seek=40 count=$(($(wc -c < $f) / 4096 - 40)) conv=notrunc", "check"),
    "order": (f"python3 -c '{ORDER}' $f", "collector"),
}


def damage(ctx, dest):
    vol = volume(ctx, "damage")
    for how, (script, who) in DAMAGE.items():
        pod = Pod(ctx, values(True), f"damage-{how}", vol)
        check(pod.start(), f"damage/{how}: the collector is ready")
        dest.off()
        rc, _ = send(ctx["net"], "logs", 4317, f"damage-{how}-held", "team-a", count=20, extra=("--body", BIG))
        held = feed(ctx, f"damage-{how}-other", 1, signals=("traces", "audit"))
        time.sleep(BATCH_WAIT)
        pod.end()
        size = int(box(vol, f"wc -c < /q/queue/{LOGFILE}"))
        check(rc == 0 and size > 1000000, f"damage/{how}: the file holds what was sent ({size} bytes)")
        box(vol, f"f=/q/queue/{LOGFILE}; {{ {script}; }} 2>/dev/null || exit 1; rm -f /q/queue/*.damaged-* /q/queue/*.backup")
        if who == "check":
            up = pod.start(init=False, seconds=25)
            check(not up, f"damage/{how} (control): without the file check the collector does not start")
            pod.end(kill=True)
            box(vol, f"[ -f /q/queue/{LOGFILE} ]")
        ok = pod.start()
        check(ok, f"damage/{how}: the collector starts again")
        if not ok:  # nothing more to learn from this one; the next starts with a new file
            print(pod.logs()[-1500:])
            pod.end(kill=True)
            box(vol, f"rm -f /q/queue/{LOGFILE}*")
            dest.on()
            continue
        said = [l for l in (pod.init_out + pod.logs()).splitlines() if "queue file damaged, moved aside" in l or "Corrupted database file renamed" in l]
        by = "check" if "queue file damaged" in pod.init_out else "collector" if said else "nobody"
        aside = box(vol, "ls /q/queue | grep -cE 'damaged-|backup' || true").strip()
        check(len(said) == 1 and by == who and aside == "1", f"damage/{how}: one line says so ({by}), one file is kept aside ({aside})")
        dest.on()
        new = feed(ctx, f"damage-{how}-new", 1)
        check(wait_for(lambda: all(dest.arrived()[i] for i in new), 60), f"damage/{how}: new records arrive")
        check(wait_for(lambda: all(dest.arrived()[i] for i in held), 60), f"damage/{how}: what waited in the undamaged files arrives")
        pod.end()
    vol = volume(ctx, "inuse")
    pod = Pod(ctx, values(True), "inuse", vol)
    check(pod.start(), "damage/inuse: the collector is ready")
    pod.end()
    box(vol, f"dd if=/dev/zero of=/q/queue/{LOGFILE} bs=4096 count=2 conv=notrunc 2>/dev/null; touch /q/queue/tempdb1")
    holder = f"{ctx['net']}-holder"
    docker("run", "-d", "--name", holder, "--user", "0", "-v", f"{vol}:/q", "--entrypoint", "python3", SHELL_IMAGE, "-c",
           f"import fcntl, time; f = open('/q/queue/{LOGFILE}', 'r+b'); fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(600)")
    try:
        check(wait_for(lambda: "held" in docker("logs", holder).stdout, 30), "damage/inuse: another process holds a damaged file open")
        up = []
        waiting = threading.Thread(target=lambda: up.append(pod.start()))
        waiting.start()
        time.sleep(25)
        kept = box(vol, "ls /q/queue | grep -c damaged- || true").strip()
        check(waiting.is_alive() and not pod.running() and kept == "0", f"damage/inuse: the file is not moved while it is held, and the collector waits ({kept} moved)")
    finally:
        docker("rm", "-f", holder, check_rc=False)
    waiting.join(90)
    left = box(vol, "ls /q/queue | grep -c damaged- || true; ls /q/queue | grep -c tempdb1 || true").split()
    check(up == [True] and left == ["1", "0"], f"damage/inuse: when it is free it is moved, a left-over copy is removed, and the collector starts ({up}, {left})")
    check(pod.init_out.count("queue file is in use by another process") == 1, f"damage/inuse: one line says why it waited ({pod.init_out.strip()[:200]})")
    pod.end()
    vol = volume(ctx, "unreadable")
    pod = Pod(ctx, values(True), "unreadable", vol)
    check(pod.start(), "damage/unreadable: the collector is ready")
    pod.end()
    before = box(vol, f"chmod 000 /q/queue/{LOGFILE}; sha256sum < /q/queue/{LOGFILE}")
    pod.init_out = ""
    check(pod.init() and pod.init_out.count("queue file could not be read, left in place") == 1 and "moved aside" not in pod.init_out,
          f"damage/unreadable: a file that cannot be read is not taken for a damaged one, and one line says so ({pod.init_out.strip()[:200]})")
    check(box(vol, f"ls /q/queue | grep -cE 'damaged-|backup' || true; sha256sum < /q/queue/{LOGFILE}").split() == ["0", *before.split()],
          "damage/unreadable: it is where it was, unchanged")


def back(ctx, dest):
    vol = volume(ctx, "back")
    disk, memory = Pod(ctx, values(True), "back-disk", vol), Pod(ctx, values(False), "back-memory")
    check(disk.start(), "back: the collector with the queue on disk is ready")
    dest.off()
    ids = feed(ctx, "back-held", 4)
    time.sleep(BATCH_WAIT)
    disk.end()
    dest.on()
    check(memory.start(), "back: the option is off, the Deployment's collector is ready")
    new = feed(ctx, "back-memory", 1)
    check(wait_for(lambda: all(dest.arrived()[i] for i in new), 60), "back: new records arrive with the option off")
    check(not any(dest.arrived()[i] for i in ids), "back: what waited on the volume is not delivered with the option off")
    memory.end()
    check(disk.start(), "back: the option is on again")
    check(wait_for(lambda: all(dest.arrived()[i] for i in ids), 60), f"back: all {len(ids)} records that waited on the volume are delivered")
    disk.end()


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    unknown = set(ONLY) - set(ALL)
    if unknown:
        raise SystemExit(f"FAIL unknown scenario in ONLY: {sorted(unknown)}")
    work = pathlib.Path(tempfile.mkdtemp(prefix="export-queue-"))
    os.chmod(work, 0o755)
    pki = work / "pki"
    pki.mkdir(mode=0o755)
    base.make_pki(pki)
    token = os.urandom(18).hex()
    ctx = {"root": root, "work": work, "net": f"export-queue-{os.getpid()}", "pki": pki, "token": token, "created": [], "volumes": [], "mounts": [],
           "secrets": {"export-credentials": {"authorization": f"Bearer {token}".encode()}, "export-ca": {"ca.crt": (pki / "ca.crt").read_bytes()},
                       "export-mtls": {"tls.crt": (pki / "client.crt").read_bytes(), "tls.key": (pki / "client.key").read_bytes()}}}
    docker("network", "create", ctx["net"])
    ran = 0
    try:
        ctx["image"] = Pod(ctx, values(True), "image").work["spec"]["template"]["spec"]["containers"][0]["image"]
        dest = Destination(ctx)
        dest.on()
        for name, fn in (("restart", restart), ("kill", lambda c, d: restart(c, d, kill=True)), ("content", content), ("full", full),
                         ("diskfull", diskfull), ("damage", damage), ("back", back)):
            if not ONLY or name in ONLY:
                print(f"== {name}", flush=True)
                fn(ctx, dest)
                ran += 1
    finally:
        for c in ctx["created"]:
            c.stop()
        for m in ctx["mounts"]:
            subprocess.run(["sudo", "-n", "umount", str(m)], check=False)
        for v in ctx["volumes"]:
            docker("volume", "rm", "-f", v, check_rc=False)
        docker("network", "rm", ctx["net"], check_rc=False)
    bad = base.results.count(False)
    print(f"{ran} scenario(s), {len(base.results)} check(s), {bad} failure(s)")
    return 1 if bad or ran != len(ONLY or ALL) else 0


if __name__ == "__main__":
    sys.exit(main())
