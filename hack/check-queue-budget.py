#!/usr/bin/env python3
"""The collectors that write to ClickHouse start without it, wait for it and stay inside their memory.

Renders the three collector charts that own ClickHouse exporters and asserts, per chart:
  1. every ClickHouse exporter has create_schema false (the tables come from krateo-observability's schema Job) and no ttl;
  2. every one retries for 6 h and has a queue sized in BYTES where the image can (core >= 0.158), in requests where it cannot (the
     deployment chart's image is core v0.118.0: `blocking`, no sizer, a queue of 600 requests that no request can exceed). A byte queue
     REFUSES when full (block_on_overflow false; the tail sampler's queue, called by its own decision loop and never by a sender, blocks),
     batches in the exporter (sending_queue.batch, bytes, max_size between the request limit and the queue) and has NO batch processor in front:
     a batch processor accepts a request and answers the sender before the queue has taken it, so a refusal there loses the data;
  3. the record's event name is copied to the attribute event.name only in pipelines that write otel_logs, never in an audit pipeline;
  4. no exporter that is not ClickHouse blocks: a destination that is down must not stop our own storage;
  5. the ORDER request limit < exporter batch max_size < queue, for every OTLP receiver that feeds a byte queue (HTTP body, gRPC message): a
     record larger than max_size is dropped when a batch is cut, so every record of an accepted request must fit it; a request larger than a
     whole queue is refused for ever; and the limit is at most half the smallest queue (what a request may grow inside the collector). The
     filelog receiver's worst batch (100 entries of the recombine cap) is at most half of the smallest queue it feeds;
  7. the audit collector with its queue ON DISK (otel-collector-daemonset auditCollector.queue.disk.enabled): every ClickHouse exporter of the audit pod keeps its
     byte queue on file_storage, and the sum of the exporters' files (max_size) x 3 (the live file, compaction's copy, one set of files a person moved aside after damage) is at most the volume's size;
  6. the sum of the byte queues of one pod, counted at HEAP_FACTOR times their size and added to BASE_MIB, stays under 90 % of the container
     memory limit (no out-of-memory kill). HEAP_FACTOR and BASE_MIB are estimates: the flood test of the release measures them.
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


def audit_disk(root):
    out = subprocess.run(["helm", "template", "t", str(root / "charts" / "otel-collector-daemonset"), "--set", "auditCollector.enabled=true",
                          "--set", "auditCollector.queue.disk.enabled=true"], capture_output=True, text=True, check=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-audit"))
    sts = next(d for d in docs if d["kind"] == "StatefulSet")
    cfg = yaml.safe_load(cm["data"]["relay"])
    ch = {k: v for k, v in cfg["exporters"].items() if k == "clickhouse" or k.startswith("clickhouse/")}
    fs = cfg["extensions"]["file_storage"]
    size = mib(sts["spec"]["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"]) * 1048576
    check(bool(ch) and all((e.get("sending_queue") or {}).get("storage") == "file_storage" for e in ch.values()),
          f"audit disk queue: every ClickHouse exporter of the audit pod ({', '.join(sorted(ch))}) keeps its queue on file_storage")
    files = len(ch) * int(fs["max_size"])
    check(all(int(e["sending_queue"]["queue_size"]) < int(fs["max_size"]) for e in ch.values()), "audit disk queue: each queue is below the file's max_size")
    check(3 * files <= size, f"audit disk queue: the sum of the files x 3 ({3 * files / 1048576:.0f} MiB) is at most the volume ({size / 1048576:.0f} MiB)")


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
                qs = int(q.get("queue_size", 0))
                bt = q.get("batch") or {}
                blocks = chart == "otel-collector-tailsampling"
                check(q.get("enabled") is True and q.get("sizer") == "bytes" and qs > 0 and q.get("block_on_overflow") is blocks,
                      f"{chart}/{name}: byte queue that {'blocks' if blocks else 'refuses'} when full")
                check(bt.get("sizer") == "bytes" and 0 < int(bt.get("min_size", 0)) <= int(bt.get("max_size", 0)) < qs and bt.get("flush_timeout") == "5s",
                      f"{chart}/{name}: batches in the exporter (bytes, max_size between the request limit and the queue)")
                total += qs / 1048576
            else:
                check(q.get("enabled") is True and q.get("blocking") is True and "sizer" not in q and 0 < int(q.get("queue_size", 0)) <= 5000,
                      f"{chart}/{name}: batch queue that blocks when full (this image has no byte sizer)")
        for name, e in cfg["exporters"].items():
            if name in ch:
                continue
            q = e.get("sending_queue") or {}
            check(not q.get("block_on_overflow") and not q.get("blocking"), f"{chart}/{name}: not ClickHouse, does not block")
        if bytes_sizer:
            pl = cfg["service"]["pipelines"]
            conns = set((cfg.get("connectors") or {}).keys())
            queue_of = {n: int((ch[n].get("sending_queue") or {}).get("queue_size", 0)) for n in ch}
            bad = [n for n, p in pl.items() if "batch" in p["processors"] and any(e in ch for e in p["exporters"])
                   and not all(r in conns for r in p["receivers"])]
            check(not bad, f"{chart}: no batch processor in front of a ClickHouse exporter, unless fed by a connector ({', '.join(bad) or 'none'})")
            # What one request may weigh: the smallest queue any pipeline fed by the receiver writes to.
            fed, fed_max = {}, {}
            for n, p in pl.items():
                qs = [queue_of[e] for e in p["exporters"] if e in ch]
                ms = [int(((ch[e].get("sending_queue") or {}).get("batch") or {}).get("max_size", 0)) for e in p["exporters"] if e in ch]
                for r in p["receivers"]:
                    if qs and r not in conns:
                        fed[r] = min(fed.get(r, 1 << 60), min(qs))
                        fed_max[r] = min(fed_max.get(r, 1 << 60), min(ms))
            rc = cfg["receivers"]
            if "otlp" in fed:
                prot = rc["otlp"]["protocols"]
                lim = {"grpc": int(prot.get("grpc", {}).get("max_recv_msg_size_mib", 0)) * 1048576 if "grpc" in prot else None,
                       "http": int(prot.get("http", {}).get("max_request_body_size", 0)) if "http" in prot else None}
                for proto, v in lim.items():
                    if v is not None:
                        check(0 < v < fed_max["otlp"] < fed["otlp"] and 2 * v <= fed["otlp"],
                              f"{chart}: otlp {proto}: request limit {v} < batch max_size {fed_max['otlp']} < smallest queue {fed['otlp']}, and at most half of it")
            if "filelog" in fed:
                rec = [o for o in rc["filelog"]["operators"] if o.get("type") == "recombine"]
                cap = int(rec[0].get("max_log_size", 1048576)) if rec else 1048576
                check(100 * cap <= fed["filelog"] // 2,
                      f"{chart}: filelog worst batch 100 x {cap} fits the smallest queue it feeds ({fed['filelog']})")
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
    audit_disk(root)
    sys.exit(1 if fails else 0)


main()
