---
type: Configuration
title: observability — the audit collector's memory
description: >-
  What the audit collector (otel-collector-daemonset, auditCollector) gets, with its queue in memory or on a volume: a 1 GiB memory limit, a Go memory
  limit of 800 MiB and a memory limiter that looks every 100 ms. What was measured, what it means for senders, and how little margin a burst of
  very large requests leaves.
resource: oci://ghcr.io/krateo-platformops/charts/otel-collector-daemonset
tags: [audit, collector, queue, memory, otlp]
timestamp: 2026-12-24T00:00:00Z
---

# The audit collector's memory

The audit pod gets a memory limit of 1 GiB (the request is 128 Mi), `GOMEMLIMIT` of 800 MiB, and a memory limiter that checks every 100 ms.

| Queue | Limit | `GOMEMLIMIT` | Limiter's interval |
|---|---|---|---|
| in memory (the default; from 0.1.73) | `auditCollector.resources.limits.memory` | `auditCollector.memory.goMemLimit` | `auditCollector.memory.limiterCheckInterval` |
| on disk (`auditCollector.queue.disk.enabled`) | `auditCollector.queue.disk.memory.limit` | `auditCollector.queue.disk.memory.goMemLimit` | `auditCollector.queue.disk.memory.limiterCheckInterval` |

`GOMEMLIMIT` must be below the limit: the render refuses it otherwise. Change both together. If a namespace has a quota on memory limits, it needs room for
1 GiB for each copy, and for one copy more during an update. The scheduler plans with the request, so a burst can use memory that the node has promised to nobody.

**What a sender sees.** When the memory limiter or a full queue refuses, the collector answers 503 (HTTP) or a refusal status (gRPC). That is no guarantee:
every request is read and unpacked before it can be refused, so enough large requests at the same moment can still end the pod (out of memory), and
Kubernetes starts it again. A sender must repeat a refused request, and one that got no answer. With the queue on disk, accepted records
survive the end of a pod or a node, as long as the volume is there. With the queue in memory they do not survive the end of the pod. In the tests below every accepted record was stored.

Why: with the queue on disk and 512 Mi, 20 requests of 7.5 MB arriving at the same moment killed the pod (out of memory, exit 137) in 4 of 5 rounds. The collector reads
each request into memory before it can refuse it, and the limiter only looked once a second.

## What was measured, with the queue on disk

Each case on a fresh collector, a real ClickHouse, a real collector image, the chart's own rendered configuration (the limit, `GOMEMLIMIT` and the
limiter come from the render, not from the test), reduced to the audit pipeline. Each large request held one large record. A request with thousands of small
records needs more memory for the same number of bytes, because every record and attribute has a structure of its own.

| Case | Rounds | Result | Peak memory |
|---|---|---|---|
| HTTP, 20 requests of 7.5 MB at once | 5 | 100 of 100 answered 200 | 517 to 700 MiB |
| HTTP, 40 requests of 7.5 MB at once | 5 | each answer 200 or 503, nobody died | 849 to 938 MiB of 1,024 |
| HTTP, 40 requests of 4 MB at once | 5 | 200 of 200 answered 200 | up to 586 MiB |
| gRPC, 20 requests of 7.5 MB at once | 3 | 60 of 60 OK | 170 to 238 MiB |
| Ordinary load (100 kB records, 4 senders each at most 40 a second, about 133 a second in all, 3 minutes) | 1 | 24,005 of 24,005 stored, the limiter refused nothing | 82 MiB |
| Storage away, queue full | 1 | 1,028 accepted, 1,028 stored, difference 0, none doubled | 608 MiB |
| Restart with a queue 511 of 512 MiB full, then drain | 1 | 536 of 536 stored | 809 MiB |
| Control: the 512 Mi settings, 20 requests of 7.5 MB | 5 | the pod died (exit 137) in 4 rounds, survived 1 | up to its limit |

The control is judged over all its rounds: one surviving round does not mean the old settings are safe.

## The margin

40 requests of 7.5 MB at the same moment reach 938 of 1,024 MiB. 60 at once were not measured. A larger burst than that is not covered by these
figures; raise `auditCollector.queue.disk.memory.limit` (and `goMemLimit`, which belongs below it) if senders can produce one. The chart already refuses
a single request above 8 MiB (`max_request_body_size`, `max_recv_msg_size_mib`).

## The queue file at its limit

The queue file may grow to three times the queue size; the chart plans for that and the render refuses a volume that cannot hold it. Measured with the shipped
values (queue 512 MiB): ClickHouse slowed so the queue sat at 90 % or more of its limit for 20 minutes (98 of 101 samples) while it was read and written all the time,
with small and large records mixed. The file grew to at most 761 MiB, 1.5 times the queue (the plan is 3 times); the collector stayed up; requests were answered 200
or, at the limit, 503. One machine, one 20-minute run, one volume size: a longer run, another size or another storage class may differ, so keep the room the render asks for. Switch the queue on in a trial first; it is off by default.

A volume filled from outside to the last MiB while the collector worked was also tried once. In that run the number of accepted and stored records was the same (difference 0).

A record can be stored more than once: a sender that repeats a request after a timeout, or a batch that was being sent when a pod stopped, arrives again. Count by
the record's id, not by rows.

## The test

`tests/audit-collector-final-docker.py` runs the cases above. The short form runs in CI: the control for up to 3 rounds of 40
requests of 7.5 MB, stopping at its first death (if all of them survive, the test is red because the fault could no longer be produced), the shipped settings for
2 rounds each of 20 and of 40 requests of 7.5 MB, and one restart with a full queue. `LONG=1` runs every case 5 times, plus storage away and the
gRPC and ordinary-load cases, and is meant for a machine.
