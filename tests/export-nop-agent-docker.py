#!/usr/bin/env python3
"""A signal that no destination of the export collector lists: accepted and discarded, and the node agent sees no failure.

The node agent (otel-collector-daemonset) forwards its logs AND its metrics to the export collector whenever
exportCollector.endpoint is set, whatever the destinations list. An export collector that has no pipeline for a signal
answers that signal with gRPC Unimplemented, and the agent counts every batch as a failed send
(otelcol_exporter_send_failed_*, which krateo_collector_records_lost and the alert "Copies for the external export are being
dropped" read). Since 0.1.8 such a signal has a pipeline of its own that ends in the `nop` exporter.

What runs, in the collector image the charts pin:
  * the node agent's config as the chart renders it with exportCollector.endpoint set (no auditEndpoint), cut to the pipelines
    `logs` and `metrics/otlp` and changed only as tests/export-senders-routing-docker.py changes it (k8sattributes out,
    ClickHouse exporters replaced by `nop`); the export exporter is exactly as rendered;
  * the REAL export collector: the ConfigMap the chart renders, with ONE destination that lists metrics and traces only
    (the shape of the 28 December test: no logs), a plain gRPC stand-in that records everything it is given, logs included;
  * the agent is sent logs that carry a planted word, and a gauge.
Two runs: the chart of this tree (expect: the gauge arrives, 0 log records and not the planted word at the stand-in, the
agent counts no failed send for logs, metrics or traces, and its sent counter for logs moved), and, as the control, the chart
as it was before (git ref OLD_REF; expect: the agent counts failed log sends, which is the failure this change removes).

Run: python3 tests/export-nop-agent-docker.py [repo-root]    (needs docker, helm, git with history, PyYAML)
Exit 0 = every check passed.
"""
import json
import pathlib
import subprocess
import sys
import tempfile
import time

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
import export_senders_lib as L  # noqa: E402

# origin/main as it was before the nop pipelines (chart 0.1.7): the control.
OLD_REF = "78ee874"
PLANTED = "PLANTEDWORDQWERTY"
FAILS = []

STAND_IN = {
    "receivers": {"otlp": {"protocols": {"grpc": {"endpoint": "0.0.0.0:4317"}}}},
    "exporters": {"file": {"path": "/out/received.jsonl", "flush_interval": "1s"}},
    "service": {"pipelines": {s: {"receivers": ["otlp"], "exporters": ["file"]} for s in ("logs", "metrics", "traces")}},
}
DESTINATIONS = {"destinations": [{"name": "d", "endpoint": "standin:4317", "protocol": "grpc", "tls": {"insecure": True},
                                  "signals": ["metrics", "traces"]}]}


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def export_relay(root, ref=None):
    """The export collector's relay config and image: of the tree, or of a git ref (git archive)."""
    if ref is None:
        relay, image, _ = L.render_chart(root, "otel-collector-export", DESTINATIONS)
        return relay, image
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(f"git -C {root} archive {ref} charts/otel-collector-export | tar -x -C {tmp}", shell=True, check=True)
        relay, image, _ = L.render_chart(tmp, "otel-collector-export", DESTINATIONS)
    return relay, image


def agent_config(root):
    values = L.export_values(audit=None)
    relay, image, _ = L.render_chart(root, "otel-collector-daemonset", values)
    cfg = L.reduce_config(relay, ["logs", "metrics/otlp"])
    cfg["exporters"] = {k: v for k, v in cfg["exporters"].items() if k.startswith("otlp_grpc/export")}
    cfg["exporters"]["nop"] = {}
    # reduce_config takes k8sattributes out (it needs the API server), so no sender would resolve to a pod, the agent would mark the metric
    # as unverified and the export collector would drop it, as it must. A stand-in at the place of k8sattributes plays the resolved
    # connection: it sets the pod uid and the namespace k8sattributes would set. The identity steps around it stay as rendered.
    procs = cfg["service"]["pipelines"]["metrics/otlp"]["processors"]
    if "transform/identity-claim" not in procs or "transform/identity-verify" not in procs:
        raise SystemExit(f"the identity steps are not in metrics/otlp: {procs}")
    cfg["processors"]["transform/stand-in-k8sattributes"] = {"metric_statements": [{"context": "resource", "statements": [
        'set(attributes["k8s.pod.uid"], "6f1c8a52-0b3d-4c1e-9a77-2d5e8b1f0a11")',
        f'set(attributes["k8s.namespace.name"], "{L.NAMESPACE}")']}]}
    procs.insert(procs.index("transform/identity-claim") + 1, "transform/stand-in-k8sattributes")
    for p in cfg["service"]["pipelines"].values():
        # the forward connector of the export copy stays: that is how the copy reaches its export pipeline when the pipeline has no batch
        p["exporters"] = list(dict.fromkeys(e if (e.startswith("otlp_grpc/export") or e in cfg.get("connectors", {})) else "nop" for e in p["exporters"]))
    return cfg, image


def run_once(root, label, export_cfg, export_image, agent_cfg, agent_image, expect_new):
    print(f"--- {label}", flush=True)
    with L.Rig("expnop") as rig:
        work, out, sdir, pods = rig.tmpdir(), rig.tmpdir(True), rig.tmpdir(), rig.tmpdir()
        (work / "agent.yaml").write_text(yaml.safe_dump(agent_cfg, sort_keys=False))
        (work / "export.yaml").write_text(yaml.safe_dump(export_cfg, sort_keys=False))
        (sdir / "standin.yaml").write_text(yaml.safe_dump(STAND_IN))
        rig.run("standin", export_image, "--config=/cfg/standin.yaml", alias="standin", mounts=[f"{sdir}:/cfg:ro", f"{out}:/out"], user="10001")
        env = {"MY_POD_IP": "0.0.0.0", "OTEL_K8S_NAMESPACE": L.NAMESPACE, "OTEL_K8S_POD_NAME": "export-0"}
        exp = rig.run("export", export_image, "--config=/cfg/export.yaml", alias=L.EXPORT_HOST, ports=(8888,), env=env,
                      mounts=[f"{work}:/cfg:ro"], user="10001")
        time.sleep(4)
        agent = rig.run("agent", agent_image, "--config=/cfg/agent.yaml", ports=(4318, 8888), env=L.collector_env(None),
                        mounts=[f"{work}:/cfg:ro", f"{pods}:/var/log/pods:ro"])
        otlp, tel = rig.host_port(agent, 4318), rig.host_port(agent, 8888)
        L.wait_until(lambda: L.port_open(otlp), "the agent's OTLP port", 60)
        time.sleep(3)
        # The agent's own path for ordinary logs to the export collector is the container log FILE (its `logs` pipeline has the filelog
        # receiver only): CRI lines under /var/log/pods/<namespace>_<pod>_<uid>/<container>/, as tests/export-senders-routing-docker.py writes them.
        d = pods / "testns_filepod_6f1c8a52-0b3d-4c1e-9a77-2d5e8b1f0a11" / "app"
        d.mkdir(parents=True)
        for i in range(5):
            with open(d / "0.log", "a") as fh:
                fh.write(time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".000000000Z stdout F reconciling {PLANTED} {i}\n")
            L.post(otlp, "/v1/metrics", L.gauge_req("export.test.gauge", i + 1))
            time.sleep(1)

        def counters():
            rows = L.telemetry(tel)
            def tot(prefix):
                return sum(v for n, l, v in rows if n.startswith(prefix) and l.get("exporter", "").startswith("otlp_grpc/export"))
            return {k: tot(f"otelcol_exporter_{k}") for k in
                    ("send_failed_log_records", "send_failed_metric_points", "send_failed_spans", "sent_log_records", "sent_metric_points")}
        # past the batch windows of the agent and of the export collector
        L.wait_until(lambda: counters()["sent_metric_points"] > 0, "the agent to have sent metrics to the export collector", 90)
        L.wait_until(lambda: counters()["sent_log_records"] + counters()["send_failed_log_records"] > 0,
                     "the agent to have sent (or failed to send) the file log lines to the export collector", 90)
        time.sleep(12)
        c = counters()
        raw = (out / "received.jsonl").read_text() if (out / "received.jsonl").exists() else ""
        got_gauge = "export.test.gauge" in raw
        got_planted = PLANTED in raw
        got_logs = '"resourceLogs"' in raw
        print("  agent counters:", {k: int(v) for k, v in c.items()}, flush=True)
        if expect_new:
            check(got_gauge, "metrics (listed) arrived at the destination: positive control")
            check(not got_logs and not got_planted, "0 log records, and not the planted word, at the destination")
            check(c["sent_log_records"] > 0, "the agent's export exporter sent log records successfully (accepted by the export collector)")
            check(c["send_failed_log_records"] == 0 and c["send_failed_metric_points"] == 0 and c["send_failed_spans"] == 0,
                  "the agent counts NO failed send for logs, metrics or traces")
            rows = L.telemetry(rig.host_port(exp, 8888))
            nop = sum(v for n, l, v in rows if n.startswith("otelcol_exporter_sent_log_records") and l.get("exporter") == "nop")
            check(not any(n.startswith("otelcol_exporter_sent_log_records") and l.get("exporter", "").startswith("otlp_grpc/d") for n, l, v in rows),
                  "no destination exporter of the export collector carried a log record")
            print(f"  (nop exporter of the export collector: {nop:.0f} log records)", flush=True)
        else:
            check(c["send_failed_log_records"] > 0,
                  f"CONTROL ({OLD_REF}): the agent counts failed log sends, the failure the nop pipeline removes ({c['send_failed_log_records']:.0f})")
            check(got_gauge and not got_planted, "control: metrics still arrive and the logs still do not")
        sys.stdout.flush()


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    agent_cfg, agent_image = agent_config(root)
    new_cfg, image = export_relay(root)
    pipes = new_cfg["service"]["pipelines"]
    check(set(pipes) == {"logs", "metrics", "traces"} and pipes["logs"]["exporters"] == ["nop"],
          "the rendered export collector has a nop pipeline for logs and real pipelines for metrics and traces")
    run_once(root, "this tree", new_cfg, image, agent_cfg, agent_image, True)
    old_cfg, old_image = export_relay(root, OLD_REF)
    check("logs" not in old_cfg["service"]["pipelines"], f"(control) the chart at {OLD_REF} has no logs pipeline")
    run_once(root, f"control: the chart at {OLD_REF}", old_cfg, old_image, agent_cfg, agent_image, False)
    print(("FAILED: " + "; ".join(FAILS)) if FAILS else "all passed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
