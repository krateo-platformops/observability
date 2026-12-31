#!/usr/bin/env python3
"""The export collector's own counters of records not delivered (otel-collector-export, selfTelemetry), and the alert on them, against a real ClickHouse.

The path is the real one: the export collector as rendered pushes its counters over OTLP to the node collector as rendered, whose exporter writes
otel_metrics_sum. The node collector runs twice: from the tag in OLD_AGENT (an installation may keep that one), and from this checkout, without the cases in FIRST_ONLY. What a
container without an API server needs is cut from its config by export_senders_lib.reduce_config (k8sattributes, the node's scrapers), nothing else.
The alert is sre-export-records-not-delivered of krateo-observability's values.yaml; its `where` is run with the condition the template fills in, as HyperDX would.

Each case has a collector of its own, and each is judged by its own pod name:
  quiet      records are delivered: the counters reach the store (the receivers' refused series, at 0), and the alert is quiet. The metric's name
             is not sent to a destination even when it comes in from outside; a metric with another name is (control)
  given up   the destination is away longer than the retry time: reason send_failed
  full       the destination is away and the queue takes one batch: reason enqueue_failed
  refused    the memory limiter refuses: reason refused
  burst      the destination is away and large records come in without a pause: the memory limiter refuses in time and the process goes on, five
             collectors one after the other, each with the chart's own memory limit; then one with the queue on disk at its default size, which has
             to go on too (it need not refuse: what finds no room in the queue is not held)
  damaged    the lines about a damaged queue file and a full volume, in the node's container logs: the alert fires on each. Control: the same text in another
             container does not count
  kept       the queue is on disk and the pod is replaced in the normal way, eight times, with records of every kind waiting; the destination refuses at
             once, or takes the connection and does not answer. When it is back 0 are missing, the count in the store is 0 and the alert's query finds
             nothing. The readings come every half second here, so that one can fall between a send the stop interrupted and the end of the process.
             That such a point is left out is also shown without chance: one is sent in by hand, beside one with another error.type, which arrives
  replaced   the queue is in memory and the pod is replaced while the destination is away: not delivered, not counted, no alert. A known limit,
             written down here; the queue on disk is the answer (tests/export-queue-storage-docker.py)
For every reason: the alert is quiet before, fires after, and the store's number is the collector's own (port 8888). No label holds the destination's
address or the credential.
  over       with the hour cut to 90 seconds: the alert is quiet again after it fired, though the counter still stands above 0; a new process whose first
             reading is above 0 fires it again

Run: python3 tests/export-loss-counters-docker.py [repo-root]    (docker, helm, openssl, PyYAML, git history with tags).
ONLY=full,refused picks cases, on the older node collector alone. Exit 0 = every check passed."""
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

import yaml
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import export_senders_lib as L  # noqa: E402
import line_source  # noqa: E402
spec = importlib.util.spec_from_file_location("queue_storage", HERE / "export-queue-storage-docker.py")
Q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(Q)
check, docker, send, wait_for = Q.check, Q.docker, Q.send, Q.wait_for

OLD_AGENT = os.environ.get("OLD_AGENT", "otel-collector-daemonset-0.1.62")
AGENT = "node-collector"
NAME = "krateo_export_records_lost"
ONLY = [c for c in os.environ.get("ONLY", "").split(",") if c]
ALERTS = yaml.safe_load((HERE.parent / "charts/krateo-observability/values.yaml").read_text())["defaultAlerts"]["alerts"]
ENTRY = next(a for a in ALERTS if a["name"] == "sre-export-records-not-delivered")
RULE = line_source.fill(HERE.parent, ENTRY["where"])
BEFORE = yaml.safe_load((HERE / "fixtures/export-loss-alert.yaml").read_text())[0]  # the same alert for a krateo-observability before 0.1.140
RUNBOOK = re.findall(r"SELECT .*?(?= \. \d\. )", ENTRY["runbook"])  # the counter's query, then the log lines'


class Store:
    """ClickHouse with the platform's tables, and a node collector in front of it."""

    def __init__(self, rig, ctx, root, agent_root):
        self.rig, self.ctx = rig, ctx
        self.ch = L.ClickHouse(rig)
        self.ch.make_tables(root)
        relay, image, _ = L.render_chart(agent_root, "otel-collector-daemonset")
        pipes = ["metrics/otlp" if "metrics/otlp" in relay["service"]["pipelines"] else "metrics", "logs"]
        d = rig.tmpdir()
        (d / "relay.yaml").write_text(yaml.safe_dump(L.reduce_config(relay, pipes)))
        os.chmod(d / "relay.yaml", 0o644)
        self.pods = rig.tmpdir(world_writable=True)
        for pod, container in (("krateo-otel-export-0", "queue-file-check"), ("krateo-otel-export-0", "otel-collector-export"), ("another-0", "app")):
            (self.pods / f"krateo-system_{pod}_6f1c8a52-0b3d-4c1e-9a77-2d5e8b1f0a11" / container).mkdir(parents=True)
        self.agent = rig.run("agent", image, "--config=/conf/relay.yaml", alias=AGENT, env=L.collector_env(self.ch), user="0",
                             mounts=[f"{d}:/conf:ro", f"{self.pods}:/var/log/pods:ro"], ports=(4317,))
        L.wait_until(lambda: "Everything is ready" in rig.logs(self.agent), "the node collector", 60)

    def line(self, pod, container, text):
        f = self.pods / f"krateo-system_{pod}_6f1c8a52-0b3d-4c1e-9a77-2d5e8b1f0a11" / container / "0.log"
        with open(f, "a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.000000000Z stdout F {text}\n")

    def alert(self, where=RULE):
        return self.ch.q(f"SELECT {where}") == "1"

    def counted(self, pod, reason):
        """The last value of the pod's counters of one reason, over all of its series."""
        r = self.ch.q(f"SELECT toInt64(sum(v)) FROM (SELECT max(Value) AS v FROM otel_metrics_sum WHERE MetricName = '{NAME}' AND ResourceAttributes['k8s.pod.name'] = '{pod}' "
                      f"AND Attributes['reason'] = '{reason}' GROUP BY cityHash64(Attributes), StartTimeUnix)")
        return int(r or 0)

    def clear(self):
        time.sleep(12)  # what the node collector still holds of the case before is written first
        for t in ("otel_metrics_sum", "otel_logs"):
            self.ch.q(f"TRUNCATE TABLE {t}")


class Export(Q.Pod):
    """An export collector with a pod name of its own, whose counters go to the node collector every 5 seconds."""

    def __init__(self, ctx, name, disk=False, memory=None, **delivery):
        v = Q.values(disk)
        v["delivery"].update(delivery)
        v["selfTelemetry"] = {"endpoint": f"{AGENT}:4317", "intervalSeconds": 5}
        super().__init__(ctx, v, name, Q.volume(ctx, name) if disk else None)
        self.pod, self.memory = f"krateo-otel-export-{name}", memory

    def args(self, c):
        out = [a.replace("OTEL_K8S_POD_NAME=export-test", f"OTEL_K8S_POD_NAME={self.pod}") for a in super().args(c)]
        return out + (["--memory", self.memory] if self.memory else [])


def case(ctx, store, dest, pod, reason, counter, feed):
    """One case: quiet before, records not delivered, the alert after, and the store's number against the collector's own."""
    label = reason
    store.clear()
    check(pod.start(), f"{label}: the export collector is ready")
    check(not store.alert(), f"{label}: the alert is quiet before")
    dest.off()
    feed()

    def own():
        return int(sum(v for k, v in pod.metrics().items() if k.startswith(counter) and "own.telemetry" not in k and "otlp/self" not in k))
    wait_for(lambda: own() > 0, 60)
    last, same = -1, 0
    while same < 3:   # until the collector's own number stands still
        now = own()
        same, last = (same + 1, last) if now == last else (0, now)
        time.sleep(4)
    check(last > 0 and wait_for(lambda: store.counted(pod.pod, reason) == own(), 40), f"{label}: the store has {store.counted(pod.pod, reason)}, the collector counted {own()}")
    check(store.alert(), f"{label}: the alert fires")
    rows = [line.split("\t") for line in store.ch.q(RUNBOOK[0]).splitlines()]
    check(sum(float(r[8]) for r in rows if r[:2] == [pod.pod, reason]) == own(), f"{label}: the runbook's query gives the same number")
    text = store.ch.q(f"SELECT DISTINCT toString(Attributes) || toString(ResourceAttributes) FROM otel_metrics_sum WHERE MetricName = '{NAME}'")
    check("primary" in text or reason == "refused", f"{label}: the exporter's label names the destination (control)")
    check("standin" not in text and "4318" not in text and "/v1/" not in text and ctx["token"] not in text, f"{label}: no label holds the destination's address or the credential")
    kinds = set(store.ch.q(f"SELECT DISTINCT Attributes['error.type'] FROM otel_metrics_sum WHERE MetricName = '{NAME}' AND Attributes['reason'] = 'send_failed'").split())
    check(kinds <= ERROR_TYPES and (kinds or reason != "send_failed"), f"{label}: error.type holds only fixed words ({sorted(kinds)})")
    pod.end(kill=True)  # before the destination is back: what the queue holds is not of interest
    dest.on()


def quiet(ctx, store, dest):
    store.clear()
    pod = Export(ctx, "quiet", disk=True)
    check(pod.start(), "quiet: the export collector is ready")
    ids = Q.feed(ctx, "quiet", 2)
    for name in (NAME, "another_metric"):
        rc, _ = send(ctx["net"], "metrics", 4317, f"quiet-{name}", "team-a", count=1, extra=("--otlp-metric-name", name))
        check(rc == 0, f"quiet: a metric named {name} is accepted")
    check(wait_for(lambda: all(dest.arrived()[i] for i in [*ids, "quiet-another_metric"]), 60), "quiet: the records are delivered, the metric with another name too (control)")
    zero = wait_for(lambda: store.ch.q(f"SELECT count() FROM otel_metrics_sum WHERE MetricName = '{NAME}' AND Attributes['reason'] = 'refused' AND ResourceAttributes['k8s.pod.name'] = '{pod.pod}'") != "0", 60)
    check(zero, "quiet: the collector's counters reach the store")
    check(not dest.arrived()[f"quiet-{NAME}"], f"quiet: {NAME} is not sent to a destination")
    names = store.ch.q("SELECT DISTINCT MetricName FROM otel_metrics_sum")
    check(names == NAME, f"quiet: nothing else of the collector's own metrics is stored ({names.split()})")
    check(not store.alert(), "quiet: the alert is quiet")
    more = sorted({k.split("{")[0] for k in pod.metrics() if re.match(r"http_|rpc_|otelcol_exporter_(enqueue_size|queue_batch_send_size)", k)})
    check(not more, f"quiet: port 8888 has no metric of the detailed level ({more[:4]})")
    dest.off()
    held = Q.feed(ctx, "quiet-held", 1, signals=("logs",))
    time.sleep(Q.BATCH_WAIT)
    pod.end()
    check(pod.start(), "quiet: replaced while the destination is away")
    dest.on()
    check(wait_for(lambda: all(dest.arrived()[i] for i in held), 60), "quiet: what waited on the disk is delivered")
    time.sleep(12)
    check(not store.alert(), "quiet: a restart with the queue on disk delivers everything, the alert stays quiet")
    pod.end()


def given_up(ctx, store, dest):
    pod = Export(ctx, "givenup", retryMaxElapsedTime="4s")
    case(ctx, store, dest, pod, "send_failed", "otelcol_exporter_send_failed_", lambda: Q.feed(ctx, "givenup", 2))


def full(ctx, store, dest):
    pod = Export(ctx, "full", queueSize=1, numConsumers=1)
    case(ctx, store, dest, pod, "enqueue_failed", "otelcol_exporter_enqueue_failed_", lambda: [(Q.feed(ctx, f"full{i}", 1), time.sleep(6)) for i in range(4)])


def flood(ctx, pod, label, more=0):
    """300 records of 90 KB in each send, one send after the other, until the collector refuses; then `more` sends. True when it refused."""
    refusing = 0
    for i in range(24 + more):
        try:
            refusing += any(v > 0 for k, v in pod.metrics().items() if k.startswith("otelcol_receiver_refused_log_records"))
        except OSError:
            break  # the process has ended
        if refusing > more or i >= 24 and not refusing:
            break
        send(ctx["net"], "logs", 4317, f"{label}-{i}", "team-a", count=300, extra=("--batch-size", "10", "--body", Q.BIG))
    return refusing > 0


def refused(ctx, store, dest):
    pod = Export(ctx, "refused", memory="512m")
    case(ctx, store, dest, pod, "refused", "otelcol_receiver_refused_", lambda: flood(ctx, pod, "refused"))


def burst(ctx, store, dest):
    dest.off()
    for n in range(5):
        pod = Export(ctx, f"burst{n}", memory="512m")
        check(pod.start(), f"burst: collector {n + 1} of 5 is ready")
        limit = pod.work["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]
        check(limit == "512Mi", f"burst: with the chart's own memory limit ({limit})")
        says = flood(ctx, pod, f"burst{n}", more=5)
        time.sleep(3)
        state = docker("inspect", "-f", "{{.State.Status}} {{.State.OOMKilled}}", pod.name, check_rc=False).stdout.strip()
        check(says and state == "running false", f"burst: collector {n + 1} of 5 refused in time and still runs (refused: {says}; running, ended for memory: {state})")
        pod.end(kill=True)
    pod = Export(ctx, "burstdisk", disk=True, memory="512m", queueStorage={"enabled": True, "size": "4Gi", "queueBytes": 67108864})
    check(pod.start(), "burst: the collector with the queue on disk is ready")
    flood(ctx, pod, "burstdisk", more=5)
    time.sleep(3)
    state = docker("inspect", "-f", "{{.State.Status}} {{.State.OOMKilled}}", pod.name, check_rc=False).stdout.strip()
    came = sum(v for k, v in pod.metrics().items() if k.startswith("otelcol_receiver_accepted_log_records")) if state == "running false" else 0
    check(state == "running false" and came >= 300, f"burst: with the queue on disk the collector still runs (running, ended for memory: {state}; records accepted: {came:.0f})")
    pod.end(kill=True)
    dest.on()


def damaged(ctx, store, dest):
    check_line = '{"level":"error","msg":"queue file damaged, moved aside, its records are not delivered","file":"exporter_otlp_http_primary_logs","bytes":4096,"reason":"no valid header"}'
    full_line = '{"level":"error","msg":"queue volume is full, the collector starts when there is room","free":0,"needed":67108864}'
    own_line = '2026-01-01T00:00:00.000Z\tinfo\tfilestorage/extension.go:170\tCorrupted database file renamed\t{"original": "/var/lib/otelcol/queue/exporter_otlp_http_primary_logs"}'
    for container, text in (("queue-file-check", check_line), ("queue-file-check", full_line), ("otel-collector-export", own_line)):
        store.clear()
        store.line("another-0", "app", text)
        check(wait_for(lambda: store.ch.q("SELECT count() FROM otel_logs") != "0", 40) and not store.alert(), f"damaged: the text in another container is stored and does not count (control, {container})")
        store.line("krateo-otel-export-0", container, text)
        check(wait_for(store.alert, 40), f"damaged: the line of {container} fires the alert")
        check(len(store.ch.q(RUNBOOK[1]).splitlines()) == 1, f"damaged: the runbook's query shows the line of {container}, and only that")


def kept(ctx, store, dest):
    store.clear()
    pod = Export(ctx, "kept", disk=True)
    conf = pod.dir / "conf" / "relay.yaml"
    relay = yaml.safe_load(conf.read_text())
    relay["service"]["telemetry"]["metrics"]["readers"][-1]["periodic"]["interval"] = 500
    relay["processors"]["batch/self"]["timeout"] = "100ms"
    conf.write_text(yaml.safe_dump(relay, sort_keys=False))
    check(pod.start(), "kept: the export collector is ready")
    ids = []
    for n in range(8):
        hangs = n % 2 == 0
        if hangs:
            for p in dest.parts:
                docker("pause", p.name)
        else:
            dest.off()
        ids += Q.feed(ctx, f"kept-{n}", 2)
        time.sleep(Q.BATCH_WAIT)
        pod.end()
        check(pod.start(), f"kept: replaced ({n + 1} of 8) while the destination {'does not answer' if hangs else 'is away'}")
        if hangs:
            for p in dest.parts:
                docker("unpause", p.name)
        else:
            dest.on()
    wait_for(lambda: all(dest.arrived()[i] for i in ids), 90)
    missing = [i for i in ids if not dest.arrived()[i]]
    check(not missing, f"kept: sent {len(ids)}, missing {len(missing)} {missing[:4]}")
    last = Q.feed(ctx, "kept-last", 1, signals=("logs",))  # a process has counters once a record has reached it, and the ninth has only sent what waited
    check(wait_for(lambda: all(dest.arrived()[i] for i in last), 60), "kept: the ninth process takes a new record")
    time.sleep(12)
    seen = int(store.ch.q(f"SELECT uniqExact(ResourceAttributes['service.instance.id']) FROM otel_metrics_sum WHERE MetricName = '{NAME}' AND ResourceAttributes['k8s.pod.name'] = '{pod.pod}'"))
    check(seen == 9, f"kept: the counters of all 9 processes are in the store (control: {seen})")
    rows = store.ch.q(f"SELECT toString(Attributes), max(Value) FROM otel_metrics_sum WHERE MetricName = '{NAME}' AND ResourceAttributes['k8s.pod.name'] = '{pod.pod}' AND Value > 0 GROUP BY 1")
    check(not rows, f"kept: the count in the store stays at 0 ({rows[:300]})")
    check(not store.alert(), "kept: the alert's query finds nothing")
    for kind in ("Shutdown", "Unavailable"):
        rc, _ = send(f"container:{pod.name}", "metrics", 4327, "made-up", None, count=1, attrs={"k8s.pod.name": "made-up"}, extra=(
            "--otlp-endpoint", "127.0.0.1:4327", "--metric-type", "Sum", "--otlp-metric-name", "otelcol_exporter_send_failed_log_records", "--telemetry-attributes", f'error.type="{kind}"'))
        check(rc == 0, f"kept: a made-up point with error.type {kind} is accepted")
    made_up = f"SELECT DISTINCT Attributes['error.type'] FROM otel_metrics_sum WHERE MetricName = '{NAME}' AND ResourceAttributes['k8s.pod.name'] = 'made-up'"
    wait_for(lambda: store.ch.q(made_up) != "", 40)
    time.sleep(6)
    got = store.ch.q(made_up).split()
    check(got == ["Unavailable"], f"kept: a point that says the stop interrupted the send is left out, another arrives ({got})")
    pod.end()


def replaced(ctx, store, dest):
    store.clear()
    pod = Export(ctx, "replaced")
    check(pod.start(), "replaced: the export collector is ready")
    dest.off()
    ids = Q.feed(ctx, "replaced", 2)
    time.sleep(Q.BATCH_WAIT)
    pod.end()
    check(pod.start(), "replaced: with the queue in memory, while the destination is away")
    dest.on()
    after = Q.feed(ctx, "replaced-after", 1)
    check(wait_for(lambda: all(dest.arrived()[i] for i in after), 60), "replaced: new records arrive (control)")
    time.sleep(12)
    check(not any(dest.arrived()[i] for i in ids), "replaced: what waited in memory is not delivered")
    counted = sum(store.counted(pod.pod, r) for r in ("send_failed", "enqueue_failed"))
    check(counted == 0 and not store.alert(), f"replaced: it is not counted and the alert is quiet, as docs/export.md says ({counted})")
    pod.end()


def over(ctx, store, dest):
    short = RULE.replace("INTERVAL 3600 SECOND", "INTERVAL 90 SECOND")
    store.clear()
    pod = Export(ctx, "over", retryMaxElapsedTime="4s")
    check(pod.start(), "over: the export collector is ready")
    dest.off()
    Q.feed(ctx, "over", 1)
    check(wait_for(lambda: store.alert(short), 60), "over: the alert fires on records not delivered")
    check(wait_for(lambda: not store.alert(short), 180), "over: it is quiet again when that is over")
    seen = "SELECT DISTINCT ResourceAttributes['service.instance.id'] FROM otel_metrics_sum"
    old = ", ".join(f"'{i}'" for i in store.ch.q(seen).split())
    fresh = int(store.ch.q(f"SELECT count() FROM otel_metrics_sum WHERE MetricName = '{NAME}' AND Value > 0 AND TimeUnix > now() - INTERVAL 30 SECOND"))
    check(fresh > 0, "over: while the counter still comes in above 0 (control)")
    pod.end(kill=True)
    check(pod.start(), "over: a new process")
    time.sleep(15)  # more than two readings
    check(not store.alert(short), "over: a new process alone does not fire it")
    Q.feed(ctx, "over-again", 1)
    check(wait_for(lambda: store.alert(short), 60), "over: records the new process does not deliver fire it")
    first = store.ch.q(f"SELECT min(v) FROM (SELECT argMin(Value, TimeUnix) AS v FROM otel_metrics_sum WHERE MetricName = '{NAME}' AND Attributes['reason'] = 'send_failed' "
                       f"AND ResourceAttributes['service.instance.id'] NOT IN ({old}) GROUP BY ResourceAttributes['service.instance.id'], cityHash64(Attributes))")
    check(old and float(first or 0) > 0, f"over: though the first reading of its counter is already above 0 ({first})")
    dest.on()
    pod.end(kill=True)


# what the collector puts into error.type: a fixed word of its own, or the name of a gRPC code; never a text of the destination
ERROR_TYPES = {"Canceled", "Deadline_Exceeded", "_OTHER", "Unknown", "InvalidArgument", "DeadlineExceeded", "NotFound", "AlreadyExists", "PermissionDenied",
               "ResourceExhausted", "FailedPrecondition", "Aborted", "OutOfRange", "Unimplemented", "Internal", "Unavailable", "DataLoss", "Unauthenticated"}
FIRST_ONLY = {"burst", "kept", "replaced", "over"}  # they do not depend on the node collector: run once
CASES = {"quiet": quiet, "given up": given_up, "full": full, "refused": refused, "burst": burst, "damaged": damaged, "kept": kept, "replaced": replaced, "over": over}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    old = pathlib.Path(tempfile.mkdtemp(prefix="old-agent-"))
    r = subprocess.run(f"git -C {root} archive {OLD_AGENT} charts/otel-collector-daemonset | tar -x -C {old}", shell=True, capture_output=True, text=True)
    if not (old / "charts/otel-collector-daemonset/Chart.yaml").is_file():
        raise SystemExit(f"FAIL the node collector at {OLD_AGENT} is not available (git tags needed): {r.stderr[-200:]}")
    agents = [(OLD_AGENT, old), ("this checkout", root)][:1 if ONLY else 2]
    ran = 0
    count = lambda text: text.split(" + (SELECT count() FROM otel_logs", 1)[0]
    check(count(BEFORE["where"]) == count(RULE) and "krateo_export_records_lost" in count(RULE), "the entry for older versions of krateo-observability asks the counter the same question")
    for label, agent_root in agents:
        print(f"##### node collector: {label}", flush=True)
        with L.Rig("export-counters") as rig:
            work = rig.tmpdir()
            pki = work / "pki"
            pki.mkdir(mode=0o755)
            Q.base.make_pki(pki)
            token = os.urandom(18).hex()
            ctx = {"root": root, "work": work, "net": rig.net, "pki": pki, "token": token, "created": [], "volumes": [], "mounts": [],
                   "secrets": {"export-credentials": {"authorization": f"Bearer {token}".encode()}},
                   "files": {"export-ca": {"ca.crt": pki / "ca.crt"}, "export-mtls": {"tls.crt": pki / "client.crt", "tls.key": pki / "client.key"}}}
            try:
                ctx["image"] = Export(ctx, "image").work["spec"]["template"]["spec"]["containers"][0]["image"]
                dest = Q.Destination(ctx)
                dest.on()
                store = Store(rig, ctx, root, agent_root)
                for name, run_case in CASES.items():
                    if name in ONLY or not ONLY and (label == OLD_AGENT or name not in FIRST_ONLY):
                        print(f"== {name}", flush=True)
                        run_case(ctx, store, dest)
                        ran += 1
            finally:
                for c in ctx["created"]:
                    c.stop()
                for v in ctx["volumes"]:
                    docker("volume", "rm", "-f", v, check_rc=False)
    bad = Q.base.results.count(False)
    print(json.dumps({"checks": len(Q.base.results), "failures": bad}))
    return 1 if bad or ran != (len(ONLY) or 2 * len(CASES) - len(FIRST_ONLY)) else 0


if __name__ == "__main__":
    sys.exit(main())
