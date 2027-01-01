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
     memory limit (no out-of-memory kill). HEAP_FACTOR and BASE_MIB are estimates: the flood test of the release measures them;
  8. every ClickHouse exporter of every collector chart NAMES its batch setting (sending_queue.batch), in every shape that renders one: either complete
     (sizer, min_size, max_size, flush_timeout), or `enabled: false` with a batch processor in every pipeline that writes to it. The exporter's default
     depends on its version. The deployment chart's Krateo build does not know the key: there it must be absent;
  9. the copies for the export collector (exportCollector set, every collector, the replicated audit collector too): their queues refuse when full, are
     repeated for at most 120 s, have requests of at most 3 MiB (the export takes 4 MiB) and a batch step of their own that never forms a batch of the
     store's size. With ClickHouse AND the export away, every queue full: the estimate of 6 plus, for each export queue, HEAP_FACTOR times its size and
     two more copies of what is being sent (the message and its compressed form) stays under 80 % of the container's limit, where GOMEMLIMIT stands.
     NOT counted: the batch steps of the export's pipelines themselves, up to 199 records for each of 8 such pipelines in the node agent (below 1 MiB
     with usual records, up to about 30 MiB with records of 20 kB). Not looked at: the three metric pipelines that end in `batch` and go to the
     export directly.
 10. the security logs (config.securityLogs): a full or failing exporter of theirs cannot refuse or hold up a row of another pipeline, and with every queue of
     the pod full, the export's copies too, the estimate of 9 stays under 80 %.
Needs helm. Run from the repository root."""
import copy, pathlib, re, subprocess, sys
import yaml

from collector_shapes import SHAPES, collector_docs, relays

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


def is_ch(name):
    return name == "clickhouse" or name.startswith("clickhouse/")


def batch_faults(cfg, krateo_build):
    """What is wrong with the batch setting of the ClickHouse exporters of one collector config ([] = nothing)."""
    out = []
    for name, e in sorted((cfg.get("exporters") or {}).items()):
        if not is_ch(name):
            continue
        q = e.get("sending_queue") or {}
        b = q.get("batch")
        if q.get("enabled") is False:  # no queue: only behind a file reader that repeats for ever, whose position is the queue
            pl = [(n, p) for n, p in cfg["service"]["pipelines"].items() if name in p["exporters"]]
            bare = [n for n, p in pl if not all(r.startswith("filelog") and (cfg["receivers"][r].get("retry_on_failure") or {}) == {"enabled": True, "max_elapsed_time": 0} for r in p["receivers"])]
            if bare or not pl:
                out.append(f"{name}: no queue, and {', '.join(bare) or 'no pipeline'} is not fed by file readers alone that repeat until it is stored")
        elif krateo_build:
            if "batch" in q:
                out.append(f"{name}: sending_queue.batch is set, and this image does not know it")
        elif not isinstance(b, dict):
            out.append(f"{name}: sending_queue.batch is not named")
        elif b.get("enabled") is False:
            bare = [n for n, p in cfg["service"]["pipelines"].items() if name in p["exporters"]
                    and not any(x == "batch" or x.startswith("batch/") for x in p.get("processors") or [])]
            if bare:
                out.append(f"{name}: batch is off and no batch processor stands in {', '.join(bare)}")
        elif not {"sizer", "min_size", "max_size", "flush_timeout"} <= set(b):
            out.append(f"{name}: batch is not complete ({sorted(b)})")
    return out


def batch_named(root):
    on_disk = {p.parent.name for p in (root / "charts").glob("otel-collector-*/Chart.yaml")}
    check(on_disk == {s[0] for s in SHAPES}, f"batch setting: every collector chart is looked at ({', '.join(sorted(on_disk))})")
    for chart, shape, args, want in SHAPES:
        docs = collector_docs(root, chart, args)
        cfgs = [c for c in relays(docs).values() if any(is_ch(n) for n in c.get("exporters") or {})]
        images = {c["image"] for d in docs if d["kind"] in ("Deployment", "DaemonSet", "StatefulSet") for c in d["spec"]["template"]["spec"]["containers"]}
        krateo = any("krateo-platformops/otel-collector:" in i for i in images)
        faults = [f for c in cfgs for f in batch_faults(c, krateo)]
        check(len(cfgs) == want and not faults, f"batch setting: {chart} [{shape}]: named on every ClickHouse exporter ({len(cfgs)} configs, want {want}; {'; '.join(faults) or 'no fault'})")
        if cfgs and not krateo:
            name = next(n for n in sorted(cfgs[0]["exporters"]) if is_ch(n))
            unnamed, bare = copy.deepcopy(cfgs[0]), copy.deepcopy(cfgs[0])
            unnamed["exporters"][name]["sending_queue"].pop("batch", None)
            bare["exporters"][name]["sending_queue"]["batch"] = {"enabled": False}
            for p in bare["service"]["pipelines"].values():
                p["processors"] = [x for x in p.get("processors") or [] if x != "batch" and not x.startswith("batch/")]
            check(bool(batch_faults(unnamed, False)) and bool(batch_faults(bare, False)), f"batch setting: control: {chart} [{shape}]: an unnamed setting, and off with no batch processor, are found")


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


def export_heap(e, signals):
    """MiB: what the queues of one export exporter are estimated to hold when they are full, one queue for each signal."""
    q = e["sending_queue"]
    size, sent = q["queue_size"] / 1048576, q["num_consumers"] * q["batch"]["max_size"] / 1048576
    return signals * (HEAP_FACTOR * size + 2 * min(size, sent))


def with_export(root):
    host, key, up = "krateo-otel-export.krateo-system.svc", "opentelemetry-collector.config.exportCollector", 8388608
    ds = ["--set", f"{key}.auditEndpoint={host}:4319", "--set", "auditCollector.enabled=true"]
    for chart, more in (("otel-collector-daemonset", ds), ("otel-collector-tailsampling", [])):
        for want in (None, up):
            docs = collector_docs(root, chart, ["--set", f"{key}.endpoint={host}:4317", *more, *(["--set", f"{key}.queueBytes={want}"] if want else [])])
            for name, cfg in sorted(relays(docs).items()):
                exp = {n: e for n, e in cfg["exporters"].items() if "/export" in n}
                pl = cfg["service"]["pipelines"]
                wl = [d for d in docs if d["kind"] in ("Deployment", "DaemonSet") and (d["metadata"]["name"].endswith("-audit") == name.endswith("-audit"))]
                lim = mib(wl[0]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"])
                store = sum(int(e["sending_queue"]["queue_size"]) for n, e in cfg["exporters"].items() if is_ch(n)) / 1048576
                copies = 0
                for n, e in sorted(exp.items()):
                    readers = {x: p for x, p in pl.items() if n in p["exporters"]}
                    q, r = e["sending_queue"], e["retry_on_failure"]
                    if not want:
                        check(q["sizer"] == "bytes" and q["block_on_overflow"] is False and not q.get("wait_for_result") and "storage" not in q and r["enabled"] is True
                              and r["max_elapsed_time"] == "120s", f"export: {name}/{n}: a byte queue that refuses when full, repeated for 120 s")
                        check(0 < q["batch"]["max_size"] <= 3 * 1048576 < q["queue_size"], f"export: {name}/{n}: requests of at most 3 MiB, below the queue ({q['queue_size']})")
                        shields = {x: p for x, p in readers.items() if all(c.startswith("forward/export-") for c in p["receivers"])}
                        check(bool(shields) and all(p["processors"] == ["batch/export"] for p in shields.values()) and cfg["processors"]["batch/export"]["send_batch_max_size"] <= 200,
                              f"export: {name}/{n}: {len(shields)} pipelines with the small batch step")
                    copies += export_heap(e, len({x.split("/")[0] for x in readers}))
                heap = BASE_MIB + HEAP_FACTOR * store + copies
                ml = cfg["processors"]["memory_limiter"]
                soft = lim * (ml["limit_percentage"] - ml["spike_limit_percentage"]) / 100
                room = lambda c: max(0, min(store, (soft - BASE_MIB - c) / HEAP_FACTOR))  # noqa: E731
                print(f"     export, queueBytes {(want or 4194304) // 1048576} MiB: {name}: ClickHouse queues {store:.0f} MiB, copies {copies:.0f} MiB of heap, all full {heap:.0f} MiB of {lim:.0f} MiB; "
                      f"before the limiter refuses, the ClickHouse queues hold {room(copies):.0f} MiB (without copies {room(0):.0f})")
                if not want:
                    check(heap <= 0.8 * lim, f"export: {name}: with ClickHouse and the export away, all queues full: {heap:.0f} MiB, under 80 % of {lim:.0f} MiB")
                elif name.endswith("-agent"):
                    check(heap > 0.8 * lim, f"export: control: {name}: with 8 MiB a queue the same sum ({heap:.0f} MiB) is above 80 %: the default can't be 8 MiB with this limit")
    docs = collector_docs(root, "otel-collector-deployment", ["--set", f"{key}.endpoint={host}:4317"])
    cfg = next(iter(relays(docs).values()))
    e = cfg["exporters"]["otlp/export"]
    q, r = e["sending_queue"], e["retry_on_failure"]
    check(q == {"enabled": True, "num_consumers": 2, "queue_size": 24} and r["max_elapsed_time"] == "120s" and "batcher" not in e,
          f"export: otel-collector-deployment/otlp/export: at most 24 batches wait and 2 are being sent, for each signal; this image has no byte sizer ({q})")
    lim, ml = mib("512Mi"), cfg["processors"]["memory_limiter"]
    soft = lim * (ml["limit_percentage"] - ml["spike_limit_percentage"]) / 100
    print(f"     export: otel-collector-deployment: with the export away (ClickHouse there) the copies stay below the limiter while a batch of 5 s is under "
          f"{(soft - BASE_MIB) / (2 * (HEAP_FACTOR * 26 + 2 * 2)):.1f} MiB on average; with both away the queues hold the same objects")


def security_logs(root):
    """config.securityLogs: a full or failing exporter of it cannot refuse a row of otel_logs or of the audit trail, and its queue fits beside all others."""
    values = ["-f", "tests/fixtures/security-logs-values.yaml"]
    export = "opentelemetry-collector.config.exportCollector"
    host = "krateo-otel-export.krateo-system.svc"

    def faults(cfg):
        out, pl = [], cfg["service"]["pipelines"]
        for n, p in pl.items():
            mine = [e for e in p["exporters"] if e.startswith("clickhouse/security")]
            if not mine:
                continue
            if mine != p["exporters"]:
                out.append(f"{n} also writes to {[e for e in p['exporters'] if e not in mine]}")
            if not all(r.startswith("filelog/security") for r in p["receivers"]) and not (all(r.startswith("forward/security") for r in p["receivers"]) and p["processors"][-1].startswith("batch/")):
                out.append(f"{n}: a refusal of {mine} travels back to {p['receivers']}")
        for n, e in cfg["exporters"].items():
            behind = [r for p in pl.values() if n in p["exporters"] for r in p["receivers"]]
            if n.startswith("clickhouse/security") and e["sending_queue"].get("block_on_overflow") and not all(r.startswith("filelog/security") for r in behind):
                out.append(f"{n} blocks when it is full, and {behind} is not a file reader of its own")
        return out

    node = next(c for n, c in relays(collector_docs(root, "otel-collector-daemonset", values + ["--set", "opentelemetry-collector.config.securityLogs.queue.onDisk=true"])).items() if n.endswith("-agent"))
    check(not faults(node), f"security logs: queue on disk: nothing of it can refuse or hold up another pipeline ({'; '.join(faults(node)) or 'no fault'})")
    bad = copy.deepcopy(node)
    bad["exporters"]["clickhouse/security"]["sending_queue"]["block_on_overflow"] = True
    check(bool(faults(bad)), "security logs: control: a queue that blocks the gateway's rows is found")
    for more in ([], ["--set", f"{export}.endpoint={host}:4317", "--set", f"{export}.auditEndpoint={host}:4319", "--set", "auditCollector.enabled=true"]):
        docs = collector_docs(root, "otel-collector-daemonset", values + more)
        for name, cfg in sorted(relays(docs).items()):
            wl = [d for d in docs if d["kind"] in ("Deployment", "DaemonSet") and (d["metadata"]["name"].endswith("-audit") == name.endswith("-audit"))]
            lim = mib(wl[0]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"])
            pl = cfg["service"]["pipelines"]
            store = sum(int(e["sending_queue"].get("queue_size") or 0) for n, e in cfg["exporters"].items() if is_ch(n)) / 1048576
            copies = sum(export_heap(e, len({x.split("/")[0] for x, p in pl.items() if n in p["exporters"]})) for n, e in cfg["exporters"].items() if "/export" in n)
            heap = BASE_MIB + HEAP_FACTOR * store + copies
            check(not faults(cfg), f"security logs: {name}: nothing of it can refuse or hold up another pipeline ({'; '.join(faults(cfg)) or 'no fault'})")
            check(heap <= 0.8 * lim, f"security logs: {name}{', with the export copies' if more else ''}: all queues full {heap:.0f} MiB, under 80 % of {lim:.0f} MiB")
            b, q = cfg["processors"]["batch/security"], cfg["exporters"]["clickhouse/security"]["sending_queue"]
            check(b["send_batch_max_size"] <= 100 and q["batch"]["max_size"] < q["queue_size"], f"security logs: {name}: a small batch step, requests below the queue")
            for what, p in (("the batch step taken out", {"processors": ["transform/security-gateway"]}), ("the receiver of the others", {"receivers": ["otlp"]}), ("one pipeline for both tables", {"exporters": ["clickhouse", "clickhouse/security"]})):
                bad = copy.deepcopy(cfg)
                bad["service"]["pipelines"]["logs/security-gateway"].update(p)
                check(bool(faults(bad)), f"security logs: control: {what} is found")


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
                cap = max([int(o.get("max_log_size", 1048576)) for o in rec] or [1048576])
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
    with_export(root)
    security_logs(root)
    batch_named(root)
    sys.exit(1 if fails else 0)


main()
