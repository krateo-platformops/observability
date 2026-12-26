#!/usr/bin/env python3
"""The collector's loss counters tell their series apart: a REAL collector, refusals of two signals over two transports (otel-collector-daemonset).

The renames in config.selfTelemetry turn otelcol_receiver_refused_spans, _log_records and _metric_points into ONE name, krateo_collector_records_lost.
The collector writes the `signal` attribute first, so every signal is a series of its own. This runs a collector whose memory limiter refuses everything
(limit 1 MiB, checked every second) and sends it SPANS over HTTP and LOGS over gRPC (telemetrygen, the sender of the collector's own release train),
then reads krateo_collector_records_lost in ClickHouse: two series with reason=refused, one signal=traces and one signal=logs, and no row without a signal.

It reuses the helpers of collector-self-telemetry-docker.py (the rendered chart, the cut-down config, a ClickHouse made from the chart's schema).

Run: python3 tests/collector-signal-docker.py [repo-root]     Needs docker, helm and PyYAML. Exit 0 = every check passed.
"""
import importlib.util
import os
import pathlib
import sys
import tempfile
import time
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

HERE = pathlib.Path(__file__).resolve().parent
ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
sys.argv = [sys.argv[0], str(ROOT)]  # the helper module reads its own arguments at import
spec = importlib.util.spec_from_file_location("selftel", HERE / "collector-self-telemetry-docker.py")
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)
TELEMETRYGEN = "ghcr.io/open-telemetry/opentelemetry-collector-contrib/telemetrygen:v0.167.0"
fails = 0


def check(cond, msg):
    global fails
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        fails += 1
    return cond


def main():
    relay, image = st.render()
    pw = "p" + uuid.uuid4().hex[:10]
    net = "sgnet-" + uuid.uuid4().hex[:6]
    work = pathlib.Path(tempfile.mkdtemp(prefix="signal-"))
    os.chmod(work, 0o755)
    st.sh("docker", "network", "create", net)
    names = []
    try:
        ch = st.start_ch(net, pw)
        names.append(ch)
        cfg = st.runnable(relay, ch, pw)
        # the limiter refuses everything: a hard limit of 1 MiB is below what the process itself uses
        cfg["processors"]["memory_limiter"] = {"check_interval": "1s", "limit_mib": 1, "spike_limit_mib": 0}
        (work / "otel.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
        os.chmod(work / "otel.yaml", 0o644)
        col = "sgcol-" + uuid.uuid4().hex[:6]
        names.append(col)
        st.start_collector(net, image, work, col)
        time.sleep(8)  # the limiter's first check
        gen = ["docker", "run", "--rm", "--network", net, TELEMETRYGEN]
        for _ in range(3):
            # spans over HTTP (4318), logs over gRPC (4317); both are refused; the sender's exit code is not what is measured
            st.sh(*gen, "traces", "--otlp-http", "--otlp-endpoint", f"{col}:4318", "--otlp-insecure", "--traces", "20", check=False)
            st.sh(*gen, "logs", "--otlp-endpoint", f"{col}:4317", "--otlp-insecure", "--logs", "20", check=False)
            time.sleep(3)
        time.sleep(st.INTERVAL * 3 + 5)
        rows = st.ch_query(ch, pw, "SELECT DISTINCT Attributes['reason'], Attributes['signal'], Attributes['transport'], Attributes['receiver'] FROM otel_metrics_sum "
                                   "WHERE MetricName = 'krateo_collector_records_lost' ORDER BY 1, 2, 3 FORMAT TSV")
        print("series of krateo_collector_records_lost (reason, signal, transport, receiver):\n" + rows)
        got = {tuple(r.split("\t")[:3]) for r in rows.strip().splitlines() if r}
        refused = {(sg, tr) for (rs, sg, tr) in got if rs == "refused"}
        check(any(sg == "traces" for sg, _ in refused), "spans refused over HTTP: a series with signal=traces")
        check(any(sg == "logs" for sg, _ in refused), "logs refused over gRPC: a series with signal=logs")
        check(("traces", "http") in refused and ("logs", "grpc") in refused, f"and each with its transport ({sorted(refused)})")
        check(all(sg in ("logs", "metrics", "traces") for (_, sg, _) in got), "no series of the loss counter is without a signal")
        n = int(st.ch_query(ch, pw, "SELECT count() FROM (SELECT DISTINCT Attributes, ResourceAttributes FROM otel_metrics_sum WHERE MetricName = 'krateo_collector_records_lost' "
                                    "AND Attributes['reason'] = 'refused')").strip() or 0)
        check(n >= 2, f"at least two refusal series, told apart by their attributes ({n})")
        qk = st.ch_query(ch, pw, "SELECT DISTINCT arrayStringConcat(arraySort(mapKeys(Attributes)), ',') FROM otel_metrics_gauge WHERE MetricName = 'otelcol_exporter_queue_size' FORMAT TSV")
        print("attribute names of otelcol_exporter_queue_size (the queue alert groups by data_type):\n" + qk)
        check("data_type" in qk, "the queue metric carries the attribute data_type")
        nocap = st.ch_query(ch, pw, "SELECT count() FROM (SELECT Attributes['exporter'] AS e, Attributes['data_type'] AS d, countIf(MetricName = 'otelcol_exporter_queue_size') AS s, "
                                    "countIf(MetricName = 'otelcol_exporter_queue_capacity') AS c FROM otel_metrics_gauge WHERE MetricName IN "
                                    "('otelcol_exporter_queue_size', 'otelcol_exporter_queue_capacity') GROUP BY e, d) WHERE s = 0 OR c = 0 OR d = ''").strip()
        check(nocap == "0", f"every queue (exporter and data_type) has both readings, size and capacity ({nocap} without)")
        # the cause stays visible: the loss counter's rows still arrive after the rename
        check(st.lost(ch, pw, "krateo_collector_records_lost", "refused") > 0, "the refusals are counted (the sum of the series' own largest values is above 0)")
    finally:
        for n_ in names:
            st.sh("docker", "rm", "-f", n_, check=False)
        st.sh("docker", "network", "rm", net, check=False)
    print(f"{'FAILED' if fails else 'OK'}: {fails} failed check(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
