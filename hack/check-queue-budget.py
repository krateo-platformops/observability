#!/usr/bin/env python3
"""The collectors that write to ClickHouse start without it, wait for it and stay inside their memory.

Renders the three collector charts that own ClickHouse exporters and asserts, per chart:
  1. every ClickHouse exporter has create_schema false (the tables come from krateo-observability's schema Job) and no ttl;
  2. every one retries for 6 h and has a queue that blocks when full (the last resort), sized in BYTES where the image can (core >= 0.158),
     in batches where it cannot (the deployment chart's image is core v0.118.0: `blocking`, no sizer);
  3. the record's event name is copied to the attribute event.name only in pipelines that write otel_logs, never in an audit pipeline;
  4. no exporter that is not ClickHouse blocks: a destination that is down must not stop our own storage;
  5. the sum of the byte queues of one pod, counted at HEAP_FACTOR times their size and added to BASE_MIB, stays under 90 % of the container
     memory limit (no out-of-memory kill) and above the memory limiter's soft limit (the limiter refuses first, so a sender gets a clean,
     retryable refusal and not a call that hangs). HEAP_FACTOR and BASE_MIB are estimates: the flood test of the release measures them.
Needs helm. Run from the repository root."""
import pathlib, re, subprocess, sys
import yaml

HEAP_FACTOR = 3
BASE_MIB = 100
HOURS6 = "6h"
CHARTS = {"otel-collector-daemonset": True, "otel-collector-deployment": False, "otel-collector-tailsampling": True}  # chart: byte sizer
fails = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        fails.append(msg)


def mib(s):
    m = re.fullmatch(r"(\d+)\s*(Mi|Gi|M|G)?", str(s))
    n, u = int(m.group(1)), m.group(2)
    return n * {"Mi": 1, "M": 1, "Gi": 1024, "G": 1024, None: 1 / 1048576}[u]


def render(root, chart):
    out = subprocess.run(["helm", "template", "t", str(root / "charts" / chart)], capture_output=True, text=True, check=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    wl = next(d for d in docs if d["kind"] in ("Deployment", "DaemonSet"))
    return yaml.safe_load(cm["data"]["relay"]), wl["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    for chart, bytes_sizer in CHARTS.items():
        cfg, limit = render(root, chart)
        ch = {k: v for k, v in cfg["exporters"].items() if k == "clickhouse" or k.startswith("clickhouse/")}
        check(bool(ch), f"{chart}: has ClickHouse exporters ({', '.join(sorted(ch))})")
        total = 0
        for name, e in sorted(ch.items()):
            q = e.get("sending_queue") or {}
            check(e.get("create_schema") is False and "ttl" not in e, f"{chart}/{name}: create_schema false and no ttl")
            check((e.get("retry_on_failure") or {}).get("max_elapsed_time") == HOURS6, f"{chart}/{name}: retries for {HOURS6}")
            if bytes_sizer:
                check(q.get("enabled") is True and q.get("sizer") == "bytes" and q.get("block_on_overflow") is True and int(q.get("queue_size", 0)) > 0,
                      f"{chart}/{name}: byte queue that blocks when full")
                total += int(q.get("queue_size", 0)) / 1048576
            else:
                check(q.get("enabled") is True and q.get("blocking") is True and "sizer" not in q and 0 < int(q.get("queue_size", 0)) <= 5000,
                      f"{chart}/{name}: batch queue that blocks when full (this image has no byte sizer)")
        for name, e in cfg["exporters"].items():
            if name in ch:
                continue
            q = e.get("sending_queue") or {}
            check(not q.get("block_on_overflow") and not q.get("blocking"), f"{chart}/{name}: not ClickHouse, does not block")
        if chart == "otel-collector-daemonset":
            pl = cfg["service"]["pipelines"]
            with_it = [n for n, p in pl.items() if "transform/event-name" in p["processors"]]
            check(bool(with_it) and all(pl[n]["exporters"] == ["clickhouse"] for n in with_it),
                  f"{chart}: transform/event-name only in pipelines that write otel_logs ({', '.join(with_it)})")
            check(all(not ("clickhouse/audit" in p["exporters"] and "transform/event-name" in p["processors"]) for p in pl.values()),
                  f"{chart}: no audit pipeline carries it, so a record cannot reach krateo_audit through its event name")
        ml = cfg["processors"]["memory_limiter"]
        check(ml.get("check_interval") == "1s", f"{chart}: the memory limiter checks every second (a 5 s gap lets a flood fill the queue first)")
        if bytes_sizer:
            lim = mib(limit)
            soft = lim * (ml["limit_percentage"] - ml["spike_limit_percentage"]) / 100
            heap = BASE_MIB + HEAP_FACTOR * total
            print(f"     {chart}: queues {total:.0f} MiB, estimated heap when full {heap:.0f} MiB, soft limit {soft:.0f} MiB, container {lim:.0f} MiB")
            check(heap <= 0.9 * lim, f"{chart}: the full queues leave the pod under 90 % of its limit")
            check(heap > soft, f"{chart}: the memory limiter's soft limit is reached before the queues are full")
    sys.exit(1 if fails else 0)


main()
