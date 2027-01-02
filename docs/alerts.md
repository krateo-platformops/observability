---
type: Configuration
title: observability — the default alert set
description: The Alert CRs (40 rendered by default, 47 with `extended`, 48 with `extended` and `sessionRelay.enabled`) and 8 Metric CRs the chart seeds, among them the SLO objects adopted from a production cluster (0.1.52), the measured evidence behind every filter and threshold, and the three rules that decide whether an Alert can fire at all — `where` is ClickHouse SQL and not the Lucene the CRD advertises, severity needs `otel-collector-daemonset` ≥ 0.1.17 and JSON logs, and log alerts must exclude the observability stack or they diagnose themselves. Event alerts skip the DELETED copy of an expired Event.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [alerting, alerts, observability, clickhouse, hyperdx, sre, runbook]
timestamp: 2026-09-18T00:00:00Z
---

# The default alert set

Reference for `defaultAlerts.alerts` in `charts/krateo-observability/values.yaml`. The set
itself lives there; this file records the evidence behind it.

## Why this file exists

An alert whose filter never evaluates is indistinguishable from a cluster with nothing wrong.
Both sit at `OK` forever. That is not a hypothetical failure mode — it is what the five alerts
this set replaces did, from install until they were measured.

So every `where` in the set was RUN against real rows before it was written, in a single
all-or-nothing query (one syntax error anywhere fails the whole thing), and what each returned
is recorded below.

## The three rules

**1. `where` is ClickHouse SQL, not Lucene** — whatever the CRD field description says. The
reconciler copies the filter verbatim into the query's `WHERE` clause, where Lucene dies:

```
WHERE (Body:"MemoryPressure" OR Body:"DiskPressure")
-> Code: 62. DB::Exception: Syntax error: failed at position 110 (Body) ... (SYNTAX_ERROR)
```

**2. Filter on `SeverityNumber`, and only with `otel-collector-daemonset` ≥ 0.1.17 live.** Before
0.1.17 the pipeline left severity empty on every row (measured over 24h: **0 non-empty of
8,140,061**), so a severity predicate counts zero forever, and that still applies to any cluster on
an older chart. From 0.1.17, JSON log lines carry it, but non-JSON lines stay empty, so an alert on a
component that doesn't log JSON must still filter on `Body`. Use `SeverityNumber >= 17`, not
`SeverityText`: the text is the level as emitted, so `PANIC` and `ERROR+1` don't match `'ERROR'`.

**3. Log alerts must exclude the observability stack; event alerts need not.** HyperDX writes
the query it is running into its own container logs, so a log alert searching for a word finds
the line in which the platform echoed that word and diagnoses itself. Container logs carry
`telemetry.source = ''` and events carry `'k8s-events'`, so scoping to events is a structural
guard; scoping to logs needs the explicit `ServiceName NOT IN (...)` exclusion.

The incident pipeline counts as part of that stack. `incident-controller` logs `Reconciler error`
for each Incident it cannot reconcile, and the incident checks it runs in `krateo-incident-checks`
raise their own events. On a production cluster (24h to 2026-10-05) the former were 21,440 rows, which kept
`sre-krateo-composition-reconcile-error` ALERT in all 1,440 minutes, and the check pods' `FailedMount`
(a check's ConfigMap gone before its pod mounted it) were 57 of the 131 rows
`sre-volume-attach-failure` matched. Every alert that fires opens an Incident, so an alert on
this pipeline's own noise keeps feeding itself. The log alerts exclude `incident-controller`, and
`sre-volume-attach-failure` skips `krateo-incident-checks`:

| alert, 24h on a production cluster | rows before | rows after | minutes ALERT before | after | still matches |
|---|---|---|---|---|---|
| `sre-krateo-composition-reconcile-error` | 21,446 | 11 | 1,440 | 30 | core-provider CompositionDefinition errors, mongodb-operator |
| `sre-volume-attach-failure` | 131 | 74 | 124 | 55 | FailedMount in kube-system and gmp-system, FailedAttachVolume in krateo-system |

"Minutes ALERT" counts the minutes whose trailing 15 minutes held at least the threshold.

The controller is being renamed `incident-provider`, and its OTel `service.name` changes with it.
Until no cluster runs a build that logs as `incident-controller`, either name can be writing these
lines, so every list excludes both, `'incident-controller', 'incident-provider'`. Dropping the old
name is a separate change, made once the rename has rolled out everywhere.

## An event the platform makes by itself (0.1.138)

An alert that waits for "any event" is only as good as the cluster is busy: a quiet cluster can go half an hour without one, with nothing wrong. The maintenance-window
sync (`maintenanceSync`, on by default) is a CronJob that runs every 5 minutes, and Kubernetes writes an event, reason `SuccessfulCreate`, for every Job it starts a pod for. So
`sre-kubernetes-events-missing` waits for that event: on the default schedule a window of 30 minutes holds six. It needs no further program and no further permission.

- **Where the sync runs at least every 10 minutes** (`maintenanceSync`, `schemaApplier` and `clickstack.clickhouse` enabled, `maintenanceSync.schedule` every minute or `*/N * * * *` with N up
  to 10) the alert is in the core tier and counts that event. The entry in `defaultAlerts.alerts` holds this form under `fromMaintenanceSync`: `where`, and optionally `tier`, `description` and
  `runbook`, take the place of the entry's own fields. `%SYNC_NAMESPACE%` and `%SYNC_CRONJOB%` in them become the CronJob's namespace and name. The name may stand
  anywhere in the Job's name, so the Jobs of the CronJob's earlier name, with the namespace in front, count too and the alert stays silent through an upgrade and a step back.
- **Elsewhere** the entry renders as it stands: any event, extended tier.
- **It has two causes, and the alert says so.** The events do not arrive, or the Job is not started: the CronJob is suspended, or it cannot make its pod. Look at the CronJob first,
  `kubectl get cronjob` tells the two apart. A Job that starts and then fails is not a cause: its event is about the start, and `sre-job-failed` is the alert for it.
- Whoever switches the sync off on purpose sets `maintenanceSync.enabled: false` and does not suspend the CronJob: the alert then changes its form with the same upgrade.

`tests/events-missing-kind.py` compares the Jobs of a real cluster with the rows in ClickHouse, runs the four faults and the change of the CronJob's name; `tests/maintenance-sync-render.py` holds the two forms.

## Event alerts skip DELETED records

The collector's `k8sobjects` receiver watches Events, so it writes one row per change to an
Event: `ADDED`, `MODIFIED` as its count grows, and `DELETED` when the apiserver expires it, an
hour after its last update by default. The `DELETED` row repeats the Event's last state: same
reason, same message. An alert counting it fires a second time an hour after every failure, and
that echo opens or counts on an Incident like a real firing. On a production cluster, the two `installer`
Warnings of 2026-10-13 22:03 opened an incident, and their `DELETED` copies at 23:03 opened
another for the same problem.

So every event alert carries `JSONExtractString(Body, 'type') != 'DELETED'`. `MODIFIED` stays: it
is the Event recurring. Over the 7 days to 2026-10-19 13:00 on a production cluster, with this file's
thresholds and windows (the alerts with no rows in the window are left out):

| alert | rows before | rows after | minutes ALERT before | after |
|---|---|---|---|---|
| `sre-pod-crashloop` | 2 | 2 | 8 | 8 |
| `sre-pod-oomkilled` | 12 | 6 | 30 | 15 |
| `sre-pod-unschedulable` | 57 | 44 | 144 | 111 |
| `sre-pod-sandbox-failure` | 98 | 49 | 22 | 11 |
| `sre-probe-failing` | 266 | 223 | 184 | 156 |
| `sre-volume-attach-failure` | 14 | 10 | 15 | 15 |
| `sre-node-not-ready` | 33 | 21 | 91 | 66 |
| `sre-node-resource-pressure` | 161 | 88 | 639 | 418 |
| `sre-krateo-external-resource-failure` | 3,616 | 1,815 | 134 | 0 |
| `sre-kubernetes-warning-burst` | 5,473 | 3,211 | 254 | 190 |

"Minutes ALERT" counts the minutes whose trailing window held at least the threshold.

## Event alerts judge by when the event was last seen (0.1.139)

An Event that nobody has seen for a while can be written again: a control plane that starts and
copies its Events, a restored backup, a tool that changes a label. The collector then reads a
`MODIFIED` or `ADDED` row whose stored time is now and whose own time is old. Counting it reports a
fault that is over.

`sre-pod-crashloop`, `sre-pod-oomkilled`, `sre-image-pull-failure`, `sre-pod-evicted`,
`sre-probe-failing`, `sre-job-failed`, `sre-pod-unschedulable`, `sre-pod-sandbox-failure`,
`sre-pvc-provisioning-failure`, `sre-loadbalancer-failure` and `sre-kubernetes-warning-burst`
therefore carry `%SEEN_LATELY%`: a row counts when its Event was last seen at most **900 seconds**
before the collector read it.

- **Which time.** The newest of `series.lastObservedTime`, `lastTimestamp` and `eventTime`.
- **No time.** An Event with none of the three, or with none that can be read, counts. So does one
  dated ahead of the collector's clock, however far.
- **Why 900.** `Timestamp` is the moment the collector READ the Event, not the moment the row
  reached ClickHouse, so a row that waits in the exporter's queue keeps its age, for as long as the
  exporter tries (6 hours). What makes a fresh Event old before it is read is short: the collector
  starts its watch anew after 10 minutes, and until then it catches up on what it missed; the
  program that writes an Event tries each one for 2 minutes. Together 12 minutes, and 3 more as a
  margin. An Event of the newer kind (`events.k8s.io`) gets its last time up to 12 minutes late.
- **What it does not see.** An Event that waited in its writer for more than 15 minutes because the
  API server was away: a writer sends one after the other, so the later ones wait behind the first.
  A fault that goes on writes new ones; one that happened once in that time (an eviction) is not
  reported by these alerts. The same holds for the few Events that the collector still held when
  ClickHouse came back after more than about 50 minutes: its queue has room for that long, then it
  stops reading.
- **What it still counts.** An old Event that is written again within 15 minutes of its last time.
- **Clocks.** An Event's time comes from the clock of the program that writes it, for the kubelet the
  node's. On a node whose clock is more than 15 minutes slow, every new Event looks old, and these
  alerts are silent about what that kubelet reports; the same holds for every Event when the clock of
  the collector's node is more than 15 minutes fast. No alert here reports a wrong clock: keep the
  nodes' time synchronised. A clock that is fast on the writer's node hides nothing, but an old Event
  written again then counts for longer.

These event alerts do NOT carry it, on purpose:

| alert | why |
|---|---|
| `sre-node-not-ready`, `sre-node-resource-pressure`, `sre-node-preempted` | most of their Events are written once, when the node's state changes, and the state can last. If that one row arrives late, it is the only sign. (`FreeDiskSpaceFailed` and `ImageGCFailed` repeat; the pressure Events beside them do not) |
| `sre-volume-resize-issue` | `FileSystemResizeRequired` and `ExternalExpanding` are written once, and the volume can wait for days |
| `sre-volume-attach-failure` | it has a condition of its own, 360 seconds, because its Event repeats every 2 minutes while the fault lasts |
| the alerts on Krateo's own Events, `sre-kubernetes-events-missing` | they ask other questions |

An old Event that is written again can open the first four; look at its last time before anything
else. Where one of the eleven is about something that goes on (a pod, a claim or a load balancer that
is tried again), a new try comes at least about every 5 minutes, so a fresh Event is never far. `sre-pod-unschedulable` fires at the start of the wait: the scheduler writes
its Event at the first failed try and again at the second. After that it writes the same Event only
every 30 minutes, with a last time of a few minutes before. Those rows count too, however long ago
the wait began; between two of them the alert can return to OK while the pod still waits, as before.

The runbooks that list Events show the Event's own time, not the stored one. An Event without a time of its own is shown with the time it was read; the column `time_is` says which of the two it is.
`tests/event-seen-lately-docker.py` holds all of this.

## Measured behaviour

Counts are matching rows over **7 days** on a live cluster (a production cluster). **A zero is not a
defect** — it means that failure mode did not occur in the window, which is the healthy state
for most of this list. The number establishes that the clause *evaluates*; it says nothing
about whether your cluster has that problem.

| alert | tier | source | threshold | window | rows in 7d |
|---|---|---|---|---|---|
| `sre-pod-crashloop` | core | events | above 0 | 5m | 69 |
| `sre-pod-oomkilled` | core | events, `OOMKilling` and (0.1.137) the kubelet's `SystemOOM`; (0.1.139) a gate on `otel_metrics_gauge`: a container's `k8s.container.restarts` rose and its last end has the reason `OOMKilled` | above 0 | 5m | 3 (events only) |
| `sre-image-pull-failure` | core | events, the same event (pod and message) failing for 180 s or longer (0.1.128) | above 0 | 5m | 0 |
| `sre-pod-unschedulable` | core | events | above 0 | 15m | 0 |
| `sre-pod-evicted` | core | events | above 0 | 5m | 0 |
| `sre-pod-sandbox-failure` | core | events | above 0 | 5m | 0 |
| `sre-probe-failing` | core | events, liveness or startup probe event repeated 3+ times | above 5 | 15m | 1 (0 firing windows) |
| `sre-container-not-ready` | core | metric `k8s.container.ready`, max per container | below 1 for 5 consecutive 1m windows | 1m | 1 firing run (the CMP team's test) |
| `sre-platform-part-down` | core | metric `k8s.deployment.available`, one alert per entry of `defaultAlerts.platformParts` | below 1 for 10 consecutive 1m windows | 1m | n/a (0.1.142) |
| `sre-job-failed` | core | events; `DeadlineExceeded` (0.1.130) and `PodFailurePolicy` (0.1.136) only on a Job | above 0 | 15m | 0 |
| `sre-volume-attach-failure` | core | events | above 3 | 15m | 218 |
| `sre-pvc-provisioning-failure` | core | events | above 0 | 15m | 0 |
| `sre-node-not-ready` | core | events | above 0 | 5m | 0 |
| `sre-node-resource-pressure` | core | events | above 0 | 5m | 0 |
| `sre-node-preempted` | core | events | above 0 | 5m | 0 |
| `sre-loadbalancer-failure` | core | events | above 0 | 15m | 2,008 |
| `sre-telemetry-pipeline-stalled` | core | all rows | below 100 | 15m | 58,302,075 |
| `sre-alert-provider-stalled` | core | logs, krateo-alert-provider's "External resource is up to date" | below 5 | 15m | 331,491; per 15m window 462 to 495 (see below) |
| `sre-krateo-composition-reconcile-error` | core | logs | above 2 | 15m | 59,811 |
| `sre-krateo-composition-observe-failure` | core | logs, an object's error lines that span at least 5 minutes (0.1.137); events where container logs are not collected | above 1 (events: 3) | 15m | 930 events in 7 days (0.1.74) |
| `sre-krateo-composition-refused` | core | logs, the `composition refused` lines of a composition that span at least 5 minutes within 15 | above 1 | 15m | n/a (0.1.130, silent before core-provider 2.13.197) |
| `sre-krateo-composition-release-lost` | core | events, a Warning `ReleaseLost` of a composition controller | above 1 | 15m | n/a (0.1.136, silent without that event) |
| `sre-krateo-composition-objects-shared` | core | metric `composition_shared_objects` with `owner` `exists`, max per controller | above 1 for 2 consecutive windows | 15m | n/a (0.1.136, silent without that metric) |
| `sre-krateo-provider-connection-failure` | core | logs, an object's error lines that span at least 5 minutes (0.1.137); events where container logs are not collected | above 1 (events: 2) | 15m | 1,706 events |
| `sre-rest-controller-vendor-5xx` | core | logs, generated REST controllers' failed observes with a vendor 5xx | above 19 for 2 consecutive windows | 15m | 328 (1 firing run, the 2026-11-12 outage) |
| `sre-rest-controller-vendor-5xx-persistent` | core | logs, the same rows | above 3 for 4 consecutive windows | 15m | 328 (1 firing run, the 2026-11-12 outage) |
| `sre-app-panic` | core | logs | above 0 | 15m | 0 |
| `sre-app-out-of-memory` | core | logs | above 0 | 15m | 0 |
| `sre-assistant-crashed` | core | logs, a gate: in the last hour a container named `kagent` wrote a line that is not JSON with a phrase of the two alerts above, or its `k8s.container.restarts` rose | above 1 | 15m | n/a (0.1.138, the crash report needs otel-collector-daemonset 0.1.73) |
| `sre-certificate-expiry-warning` | core | logs | above 0 | 1h | 7,434 |
| `sre-gateway-config-rejected` | core | logs, the controller's "ADS: ACK ERROR" line, with a 24 h look-back gate | above 1 | 15m (1d until 0.1.115, which HyperDX looked at once a day) | n/a (0.1.114, no real line yet) |
| `sre-gateway-config-skipped` | core | logs, the controller's "ADS: CONFIG WARNING" line whose message holds a warning on a policy, backend or route key (0.1.117), with a 24 h look-back gate | above 1 | 15m (1d until 0.1.115) | n/a (0.1.114) |
| `sre-gateway-config-rejected-metric` | core, off by default | metric `agentgateway_xds_rejects_total`, increase | above 1 | 15m (1d until 0.1.115) | n/a (0.1.114, `defaultAlerts.gates.gatewayRejectsMetric`) |
| `sre-gateway-config-skipped-metric` | core, off by default (0.1.117) | metric `agentgateway_xds_warnings_total`, increase | above 1 | 15m (1d until 0.1.115) | n/a (0.1.114, needs otel-collector-daemonset 0.1.58; `defaultAlerts.gates.gatewayWarningsMetric`) |
| `sre-certificate-expires-soon`, `sre-certificate-expires-very-soon` | core | logs, the certificate probe's latest line per address, 13 h look-back gate | above 1 | 15m | n/a (0.1.117, krateo-certificate-probe) |
| `sre-certificate-wrong-name-or-chain`, `sre-certificate-not-served` | core | logs, the same lines; not served = the last two runs of an address both failed | above 1 | 15m | n/a (0.1.117) |
| `sre-certificate-probe-not-running` | core | logs, the probe's run line: last run failed, or none in 13 h | above 1 | 15m | n/a (0.1.117) |
| `sre-collector-audit-records-lost` | core | logs, a gate on `otel_metrics_sum`: a series of `krateo_collector_audit_records_lost` rose in the last 24 h | above 1 | 15m | n/a (needs otel-collector-daemonset 0.1.60) |
| `sre-collector-losing-data` | core | logs, a gate on `otel_metrics_sum`: a series of `krateo_collector_records_lost` rose in the last 24 h | above 1 | 15m | n/a (needs otel-collector-daemonset 0.1.60) |
| `sre-collector-queue-filling` | core | logs, a gate on `otel_metrics_gauge`: an exporter's `otelcol_exporter_queue_size` / `queue_capacity` stayed above 0.5 for 15 minutes (12 of 15 readings) | above 1 | 15m | n/a (needs otel-collector-daemonset 0.1.64; cannot be evaluated while ClickHouse is away) |
| `sre-collector-audit-queue-copy-gone` | core | logs, a gate on `otel_metrics_gauge`: a `...-audit-<n>` pod whose last `otelcol_exporter_queue_size` reading was above 0 and that has been silent for 15 minutes (last 24 h) | above 1 | 15m | n/a (needs otel-collector-daemonset 0.1.65 with the disk queue) |
| `sre-collector-requests-refused` | core | logs, a gate on `otel_metrics_sum`: `krateo_collector_requests_refused` rose in the last 5 minutes | above 1 | 5m | n/a (needs otel-collector-daemonset 0.1.65) |
| `sre-snowplow-register-filling` | core | logs, a gate on `otel_metrics_gauge`: `snowplow_deps` `records` / `max_records` of one pod stayed above 0.8 for 15 minutes (12 of 15 readings); pods that report `register_records` (snowplow 1.12.104 or later) are left out (0.1.141) | above 1 | 15m | n/a (0.1.136, silent without that metric) |
| `sre-snowplow-register-full` | core | logs, a gate on `otel_metrics_gauge`: the newest `snowplow_deps` `dropped_cap` of a pod that reported in the last 15 minutes is above 0 | above 1 | 15m | n/a (0.1.136, silent without that metric; cannot fire with snowplow 1.12.104 or later) |
| `sre-snowplow-memory-full` | core | logs, a gate on snowplow's line `cache.memory.full` and on `otel_metrics_sum`: 3 or more lines of one pod in 45 minutes, and at least 10 answers evicted while a page showed them, not stored or built again (`evicted_watched` + `not_stored` + the rise of `snowplow_customer_serves_cold_total`, `cause` `evicted_memory`) | above 1 | 15m | n/a (0.1.141, needs snowplow 1.12.104) |
| `sre-snowplow-object-not-refreshed` | core | logs, snowplow's line `cache.store.repair_unsupported` | above 1 | 15m | n/a (0.1.136, silent without that line) |
| `sre-snowplow-api-server-unreachable` | core | logs, a gate on `otel_metrics_sum`: `snowplow_informer_watch` (`confirm_retained_unknown_total` + `watch_errors_total`) of one pod rose by at least a quarter of its registered kinds in 10 of the last 16 minutes | above 1 | 5m | n/a (0.1.136, silent without those metrics) |
| `sre-snowplow-watch-quiet` | core | logs, a gate on `otel_metrics_gauge`: `snowplow_informer_servable` `watch_quiet` of one pod stayed above 0 for 15 minutes (12 of 15 readings); a pod is left out while the gate of `sre-snowplow-api-server-unreachable` holds for it | above 1 | 15m | n/a (0.1.141, needs snowplow 1.12.104) |
| `sre-collector-export-copies-dropped` | core | logs, a gate on `otel_metrics_sum`: a series of `krateo_collector_records_lost` of an export exporter rose in the last hour | above 1 | 15m | n/a (0.1.117) |
| `sre-export-records-not-delivered` | core | logs, a gate on `otel_metrics_sum` and on two log lines: a series of `krateo_export_records_lost` rose in the last hour, or the export collector's start-up check reported an error about a queue file or its volume | above 1 | 15m | n/a (0.1.140; needs otel-collector-export 0.1.10 with `selfTelemetry.endpoint`) |
| `sre-jwt-in-telemetry` | core | logs | above 1 | 15m | 0 (see below) |
| `sre-jwt-in-traces` | core | traces | above 1 | 15m | 0 of 45,180 spans |
| `sre-credential-header-in-traces` | core | traces | above 1 | 15m | 0 in 7 days (0.1.38) |
| `sre-clickhouse-disk-headroom` | core | metric `ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes`, max | below 3 GiB | 5m, two windows in a row | n/a (0.1.30; source changed in 0.1.60, max since 0.1.66, 5m x 2 since 0.1.122) |
| `sre-volume-filling` | core | metric `k8s.volume.used_percent`, min per namespace and claim | above 80 for 2 consecutive 15m windows | 15m | n/a (0.1.115, needs otel-collector-daemonset 0.1.60) |
| `sre-volume-almost-full` | core | metric `k8s.volume.used_percent`, min per namespace and claim | above 90 | 15m | n/a (0.1.115, needs otel-collector-daemonset 0.1.60) |
| `sre-alert-refused` | core | logs, alert-provider's refusal line, with a 24 h look-back gate | above 1 | 15m | n/a (0.1.115) |
| `sre-widget-request-loop` | core | traces, the span `krateo.widget.read.loop` of `krateo-frontend` | above 1 | 15m | n/a (0.1.115, silent until the portal writes the span) |
| `sre-audit-export-failing` | core | logs, a failure line newer than the recovery line of the same pod (paired by the pod's name, per signal, last 2 h) counted only once it is 5 minutes old, and not for a pod that is gone, or a `dropped: the export queue was full` line or an `otel export/sdk error` line about `/v1/logs` or a rest-dynamic-controller's plain line about a request given up or a `not delivered before the process exited` line (all three 0.1.139) of the last 24 h | above 1 | 15m | n/a (0.1.115, silent until core-provider 2.13.185) |
| `sre-audit-queue-not-sent` | core | logs, a gate on `otel_metrics_sum`: a series of `krateo.audit.queue.not_sent` (per program, namespace, pod and reason) rose in the last 24 h, or the program's own shutdown message `audit queue: records could not be sent before shutdown` (container log: the exact `msg` or `message` of a JSON line, or the message of a plain text line, never a text that contains it) is that new | above 1 | 15m | n/a (0.1.125). It reads the counter and the line of the audit library's queue (from v0.34.0 on). |
| `sre-audit-records-waiting` | core | logs, a gate on `otel_metrics_gauge`: the newest reading of `krateo.audit.queue.waiting.oldest_age` of some program (not older than 3 minutes) is above 300 s | above 1 | 15m | only while `containerLogs` is `false` (0.1.139); needs the audit library v0.35.0 or later in the program |
| `sre-audit-program-metrics-stopped` | core | logs, a gate on `otel_metrics_gauge` and `otel_metrics_sum`: snowplow or authn sent metrics in the last 24 h, none in the last 10 min, and a pod of it was Ready all that time | above 1 | 15m | only while `containerLogs` is `false` (0.1.139) |
| `sre-audit-retention-too-short` | core | logs, the schema Job's line `schema: WARN table ...: expiry too short` or `... not as expected` about `krateo_audit` or `krateo_security_logs` in the last 49 h, from the release's own namespace | above 1 | 15m | n/a (0.1.139; fires at once where a table was made with a shorter limit) |
| `sre-security-reads-not-recorded` | core | `security_reads_check`: for 60 min no good copy of the reads of the security logs, or no new line in the server's own log or in the check; or the record differs from the server's log; or the server counted a failed write of one of its own logs; only with `global.securityLogReads.enabled` | above 1 | 5m | n/a (0.1.144) |
| `sre-security-reads-expiry-too-short` | core | `security_reads_check`: the expiry of the record of reads is shorter than `global.otelRetention.securityLogDays`, or cannot be read; only with `global.securityLogReads.enabled` | above 1 | 15m | n/a (0.1.144) |
| `sre-authn-not-running` | core | logs, no line `authn is running` of any authn pod for 130 minutes while other container logs of the namespace arrive | above 1 | 15m | n/a (off by default, `defaultAlerts.gates.authnRunningLine`) |
| `sre-authn-signing-key-changed` | core | logs, a new `keyThumbprint` in authn's hourly line in the last 24 h, or pods that show different ones for two windows of 65 minutes | above 1 | 15m | n/a (off by default, `defaultAlerts.gates.authnRunningLine`) |
| `sre-authn-certificates-not-issued` | core | logs, a gate: authn's line `certificate not issued in time` or a rise of `authn.certificate.wait.timed_out`, while `authn.certificate.issued` rose in no authn pod for about 9 minutes, or authn sends no metrics (0.1.138) | above 1 | 5m | n/a (0.1.137, off by default, `defaultAlerts.gates.authnCertificateTimeouts`, needs authn 0.108.0) |
| `sre-authn-certificates-delayed` | core | logs, the same line or counter, while `authn.certificate.issued` rose in some pod | above 1 | 5m | n/a (0.1.137, off by default, `defaultAlerts.gates.authnCertificateTimeouts`, needs authn 0.108.0) |
| `sre-authn-sign-in-errors` | core | logs, a gate on `otel_metrics_sum`: `http.server.request.count` of all authn pods rose by at least 5 for status 500 and not at all for 200, on one sign-in address in 15 minutes | above 1 | 5m | n/a (0.1.138, needs authn 0.110.0) |
| `sre-nightly-review-partial` | core | logs, the newest last line of a nightly review is `[run] PartiallyCompleted: ` and its `degraded=[...]` names a source that `defaultAlerts.nightlyReview.expectedMissing` does not | above 1 | 1h | n/a (0.1.138, off by default, `defaultAlerts.gates.nightlyReview`) |
| `sre-nightly-review-not-running` | core | logs, no last line of a nightly review for `defaultAlerts.nightlyReview.maxAgeHours` (27) hours while other container logs arrive | above 1 | 1h | n/a (0.1.138, off by default, `defaultAlerts.gates.nightlyReview`) |
| `sre-kyverno-requests-dropped` | core | logs, a gate: one line "the number of updaterequests exceeds the threshold" of Kyverno's admission or background controller in `defaultAlerts.kyverno.namespace` in the last 24 h | above 1 | 5m | n/a (0.1.147) |
| `sre-kyverno-queue-long` | core | logs, a gate on `otel_metrics_gauge`: every reading of `kyverno_updaterequest_total` in 15 minutes is at least `defaultAlerts.kyverno.queueAtLeast` (100), with a reading in 12 of the 15 minutes | above 1 | 5m | n/a (0.1.147, needs otel-collector-daemonset 0.1.79 with `config.kyvernoQueue.enabled`) |
| `sre-control-plane-rollback-repeated` | core | logs, a gate: at least 4 lines "rolling back release" of a virtual cluster's control plane in 10 minutes, per namespace | above 1 | 5m | n/a (0.1.147, off by default, `defaultAlerts.gates.controlPlaneRollback`) |
| `sre-usage-not-written` | core | logs, a gate: at least 10 lines `post failed; retried next poll` of the usage collector in 30 minutes, per tenant | above 1 | 5m | n/a (0.1.147, off by default, `defaultAlerts.gates.usageNotWritten`) |
| `sre-usage-window-lost` | core | logs, a gate: one line `showback refused the window; not retried` or `window dropped after the late limit` of the usage collector in the last 24 h | above 1 | 5m | n/a (0.1.147, off by default, `defaultAlerts.gates.usageNotWritten`) |
| `sre-check-scripts-namespace-differs` | core | logs, a line of a pod with a check script's name whose text was not stored because its namespace is not in the node collector's `scriptOutput.namespaces` (`krateo.not_stored` = `namespace not configured`) | above 1 | 15m | n/a (0.1.138, needs otel-collector-daemonset 0.1.72) |
| `sre-llm-usage-not-accepted` | core | logs, the usage writer's `usage not accepted` lines that span at least 30 minutes with no `usage accepted` after them, per namespace, part and older block (last 3 h) | above 1 | 15m | n/a (0.1.131, silent without krateo-llm-usage-writer 0.4.0) |
| `sre-llm-usage-record-refused` | core | logs, a `usage record refused` line of the usage writer in the last 24 h | above 1 | 15m | n/a (0.1.131, silent without krateo-llm-usage-writer 0.4.0) |
| `cmp-slo-api-p95` | core | metric `traces.span.metrics.duration` (snowplow), p95 | above 500 ms | 1h | n/a (0.1.52, see below) |
| `cmp-slo-api-error-ratio` | core | metric `traces.span.metrics.calls` (snowplow), share with `krateo.sli.error` = "true" | above 0.001 | 1h | n/a (0.1.52) |
| `cmp-slo-metrics-overflow` | core | metric `traces.span.metrics.calls`, overflow rows | above 1 | 1h | n/a (0.1.52) |
| `sre-rbac-denied-burst` | extended | logs | above 20 | 15m | 3,240 text rows; the snowplow arm, 0 of 407 lines from a user (7 days, 0.1.75) |
| `sre-upstream-timeouts` | extended | logs | above 50 | 15m | 1,217 |
| `sre-snowplow-credential-refused` | extended | logs | above 1 (it was above 0 until 0.1.115, which alert-provider refuses as true for every window: the alert never existed on any platform) | 15m | n/a (0.1.76, needs snowplow 1.12.91) |
| `sre-volume-resize-issue` | extended | events | above 0 | 1h | 4 |
| `sre-krateo-external-resource-failure` | extended | events | above 200 | 15m | 57,567 |
| `sre-kubernetes-warning-burst` | extended | events | above 100 | 15m | 71,291 |
| `sre-kubernetes-events-missing` | core where the maintenance-window sync runs (the default), else extended (0.1.138) | the event of the sync's own Job; else events, any | below 1 | 30m | six Jobs in 30 minutes on the default schedule; any event: quietest 30 minutes 718 (2026-11-24) |

`sre-kubernetes-warning-burst` does not count the Warning reasons `DeleteNotDeclared` and `KeptExistenceUnanswerable` (exact names, chart 0.1.79). rest-dynamic-controller (oasgen-provider 1.8.0, declared verbs) and unstructured-runtime (`releaseUnanswerableOnDelete`) emit them when a CR is deleted and its external resource is deliberately kept: correct, nothing for on-call to act on, but a bulk composition cleanup would read as a burst. The events stay in the portal's per-composition events view, whose `/events` handler is not filtered. The 71,291 above was measured before the exclusion.

### `sre-jwt-in-telemetry`: a zero that is not vacuous

Unlike the other log alerts, this one has neither `telemetry.source = ''` nor a `ServiceName`
exclusion. The first would hide `k8s-events` (chart 0.1.26). The second (chart 0.1.27) exists to stop
an alert matching its own query text, and this regex cannot match itself, while the excluded services
are the likeliest to leak: agents pass `--token eyJ...` on every kubectl call. This is the one
deliberate exception to rule 3.

This one's 7-day count is **0**, and by the rule above a zero normally establishes nothing about
whether the clause evaluates. It is established here by a **control arm** measured in the same
query:

```
rows containing  REDACTED-JWT                                839
of those, rows ALSO matching eyJ[A-Za-z0-9._-]{20,}             0
```

So the regex is live and discriminating: the collector's redaction fired 839 times in the window,
and the detector correctly matches none of those redacted rows. A zero for the detector therefore
means *no token escaped redaction*, not *the filter cannot match*.

It exists because the collector's `transform` runs `error_mode: ignore` — a redaction statement
that **fails** is skipped silently and the pipeline keeps shipping. Switching to `propagate`
would turn a redaction bug into a telemetry outage, so this detector is the only thing that
survives a skipped statement. For installer#394.

One caveat on the control: the 839 tracks whatever is currently leaking into logs. If an upstream
leak is fixed (installer#395 removes a bearer token from a URL), that count legitimately drops and
the control weakens. Re-measure it rather than assuming it holds.

## `severity`: how urgent an alert is (0.1.107)

alert-provider's Alert CRD has an optional `spec.severity`, exactly `Critical`, `High`, `Medium` or `Low`,
with no default; an incident an Alert opens copies it. A `defaultAlerts.alerts` or `extraAlerts` item takes
the same optional `severity` (the schema refuses any other value, and gives it no default). The template renders
`spec.severity` only when the entry sets it: an entry without one renders no such line, so an Alert CR
rendered without it is the same as before 0.1.107.

The rule every default was put to:

| severity | meaning |
|---|---|
| Critical | a user-facing outage, or data or billing loss, in progress (lost billing records, the telemetry disk about to fill, ingestion stopped) |
| High | a degradation, or a risk that becomes an outage without action |
| Medium | needs attention within a day |
| Low | informational or hygiene |

Where two levels fitted, the lower was taken. Every default carries one, with its one-line reason beside it
in `values.yaml` and in this table:

| alert | tier | severity | why |
|---|---|---|---|
| `sre-pod-crashloop` | core | High | a container is crash-looping, so part of a workload is down or flapping. |
| `sre-pod-oomkilled` | core | High | a container is killed at its memory limit and restarts, a degradation that repeats. |
| `sre-image-pull-failure` | core | High | the pod cannot start at all until the image or its credentials are fixed. |
| `sre-pod-unschedulable` | core | High | the pod cannot run anywhere, so the capacity or placement it needs is missing. |
| `sre-pod-evicted` | core | Medium | Kubernetes reschedules the pod; the node pressure behind it is caught by sre-node-resource-pressure. |
| `sre-pod-sandbox-failure` | core | Medium | often transient and retried by the kubelet; needs a look within a day if it persists. |
| `sre-probe-failing` | core | Medium | restarts from a failing probe, bounded by the 3+ repeats the rule requires; escalates through crash-loop. |
| `sre-container-not-ready` | core | High | a container out of the service endpoints for 5 minutes is traffic it is not serving. |
| `sre-platform-part-down` (one per part) | core | Critical | nobody can use this part of the platform until it is back. |
| `sre-job-failed` | core | Medium | the work of one Job did not run; retried or fixed within a day. |
| `sre-volume-attach-failure` | core | Medium | a pod waits on a volume; below High because the same pod shows up as unschedulable or not ready when it matters. |
| `sre-pvc-provisioning-failure` | core | Medium | new storage cannot be provisioned; existing workloads keep running. |
| `sre-node-not-ready` | core | High | a node is down or out of rotation, so its pods are lost or unschedulable. |
| `sre-node-resource-pressure` | core | High | disk, memory or PID pressure becomes evictions and an outage without action. |
| `sre-node-preempted` | core | Low | the provider reclaims a spot node on its own schedule and Kubernetes reschedules; informational. |
| `sre-loadbalancer-failure` | core | High | a service cannot get or change its cloud load balancer, so traffic cannot reach it. |
| `sre-telemetry-pipeline-stalled` | core | Critical | ingestion has stopped, so telemetry is being lost and the other alerts are blind. |
| `sre-alert-provider-stalled` | core | Critical | no Alert is evaluated while it holds, so every other alert is blind. |
| `sre-krateo-composition-reconcile-error` | core | High | controllers fail to reconcile while resources still show Ready, a degradation that goes unseen. |
| `sre-krateo-composition-observe-failure` | core | High | a composition is not reconciled against its external resource, a degradation. |
| `sre-krateo-composition-refused` | core | High | a composition is not created or updated until its values or its chart are changed. |
| `sre-krateo-composition-release-lost` | core | Medium | objects of a deleted composition are left behind; a person looks at them within a day. |
| `sre-krateo-composition-objects-shared` | core | Medium | nothing is broken yet; deleting or upgrading one of the two releases changes the other. |
| `sre-krateo-provider-connection-failure` | core | High | a provider cannot reach its system, often expired credentials; it stays down until fixed. |
| `sre-krateo-definition-not-ready` | core | High | a CompositionDefinition is not Ready for a reason outside start-up, so its compositions cannot be created or updated. |
| `sre-krateo-definition-stuck-converging` | core | Medium | a spec change older than 30 minutes is not acted on; the old version keeps serving. |
| `sre-krateo-definition-converging-too-long` | core | Medium | a definition stays creating or deleting past its bound; the existing one keeps serving. |
| `sre-krateo-definition-waiting-for-controller` | core | High | compositions wait more than 10 minutes for a controller that has no available pod, and Ready does not say so. |
| `sre-rest-controller-vendor-5xx` | core | Medium | a vendor API answers 5xx to a generated controller; the cause is on the vendor's side. |
| `sre-rest-controller-vendor-5xx-persistent` | core | Medium | the same vendor failure held for an hour; still the vendor's side, so no higher than the burst rule. |
| `sre-app-panic` | core | High | an application crashed on an unhandled error. |
| `sre-app-out-of-memory` | core | High | an application ran out of memory, a degradation that becomes an outage. |
| `sre-assistant-crashed` | core | High | a conversation stops in the middle, and nothing else may show it |
| `sre-certificate-expiry-warning` | core | Medium | an expiring or untrusted certificate becomes an outage only when it lapses; fix within a day. |
| `sre-gateway-config-rejected` | core | High | a proxy refused a configuration and keeps the one it had, so a change is not in force. |
| `sre-gateway-config-skipped` | core | Medium | the policy shows Accepted while part of it is skipped, so a protection may be missing. |
| `sre-gateway-config-rejected-metric` | core | High | the same refusal, from the controller's counter. |
| `sre-gateway-config-skipped-metric` | core | Medium | the same skip, from the controller's counter. |
| `sre-collector-audit-records-lost` | core | Critical | audit records were refused or lost by a collector (an audit exporter failed, or its queue was full and the sender was told to repeat); a refused record is repeated by its sender, a failed send is gone. |
| `sre-collector-losing-data` | core | High | a collector failed to send, queue or accept telemetry; ClickHouse or the memory limit is the usual cause. |
| `sre-collector-audit-queue-copy-gone` | core | High | a copy of the audit collector left records in its queue on its volume and stopped reporting (scaled down, or its node or zone is lost); the volume waits for a pod of the same name. |
| `sre-collector-requests-refused` | core | High | a collector refused a request as unreadable or over the size limit (HTTP 400, 413; gRPC RESOURCE_EXHAUSTED, INVALID_ARGUMENT); nothing of it was stored; the sender is told. |
| `sre-export-records-not-delivered` | core | Medium | the copy outside is incomplete for a time; ClickHouse has the data, and somebody decides whether that time has to be exported again. |
| `sre-snowplow-register-filling` | core | Medium | snowplow's register of dependencies stays above 80 percent of its limit; nothing is lost yet, and raising the limit is a planned change. |
| `sre-snowplow-register-full` | core | High | some page parts may show old data without any sign of it, and it does not end without a restart. |
| `sre-snowplow-memory-full` | core | Medium | answers stay correct; pages are slower, and an open page may stop updating by itself, until somebody gives the store more room, which is a planned change. |
| `sre-snowplow-object-not-refreshed` | core | High | pages can show an older state of these objects, and a restart is needed when it does not settle. |
| `sre-snowplow-api-server-unreachable` | core | Medium | snowplow answers from copies that can be out of date; it ends by itself when the API server answers again. |
| `sre-snowplow-watch-quiet` | core | Medium | pages can show an older state of one kind of object, marked as stale; it does not end while the subscription to that kind fails. |
| `sre-jwt-in-telemetry` | core | Critical | an access token is stored unredacted in the logs, a credential leak in progress that must be rotated now. |
| `sre-jwt-in-traces` | core | Critical | an access token is stored unredacted in the traces, a credential leak in progress that must be rotated now. |
| `sre-credential-header-in-traces` | core | Critical | a credential header got past redaction into the traces, a leak in progress that must be rotated now. |
| `sre-incident-checks-unknown` | core | Medium | an incident cannot move on by itself and waits for a person; needs attention within a day. |
| `sre-check-scripts-namespace-differs` | core | Medium | the settings of two charts disagree; nothing is broken, but the output of check scripts is not stored until they agree. |
| `sre-alert-refused` | core | Medium | an Alert object exists but nobody evaluates it, so what it watches is unwatched and looks healthy. |
| `sre-audit-export-failing` | core | High | a program's audit records do not reach the OTLP endpoint for more than 5 minutes, or a program gave up a request with them or stopped before they were sent; the records of that time may not be stored. |
| `sre-audit-queue-not-sent` | core | High | a program could not send audit records (its export queue counted them as not sent, by reason). |
| `sre-audit-records-waiting` | core | High | only without container logs: audit records have waited in a program for more than 5 minutes. |
| `sre-audit-program-metrics-stopped` | core | High | only without container logs: snowplow or authn runs, but nothing it sends has arrived for 10 minutes. It comes 10 to 25 minutes after the outage begins. |
| `sre-audit-retention-too-short` | core | Medium | records are deleted earlier than set, or the table's limit cannot be read; the date on which the first one goes is known in advance, so it is a planned repair. |
| `sre-security-reads-not-recorded` | core | High | the record of reads is behind or incomplete. A copy takes the last six hours by itself, and up to three days are copied by hand. |
| `sre-security-reads-expiry-too-short` | core | Medium | the record of reads is deleted earlier than set; a planned repair. |
| `sre-nightly-review-partial` | core | Medium | the review ran with fewer sources, so its findings are incomplete; look within the day |
| `sre-nightly-review-not-running` | core | Medium | nobody reviewed the platform last night; look within the day |
| `sre-kyverno-requests-dropped` | core | High | requests that were not taken are not made again by themselves; objects can be missing |
| `sre-kyverno-queue-long` | core | Medium | the work comes late, none of it is lost yet; look within the day |
| `sre-control-plane-rollback-repeated` | core | Medium | what ran before keeps running; the update does not arrive |
| `sre-usage-not-written` | core | High | usage is missing in the figures until a write succeeds |
| `sre-usage-window-lost` | core | High | the usage of a period is missing in the figures, and nothing tries again |
| `sre-authn-sign-in-errors` | core | Medium | sign-ins fail at one address of authn; open sessions go on. When nobody gets a certificate, `sre-authn-certificates-not-issued` is the High one |
| `sre-llm-usage-not-accepted` | core | High | LLM usage does not reach showback, so it is not in the figures and a credit cap does not act on it. |
| `sre-llm-usage-record-refused` | core | Medium | single records are not in the figures; the rest arrives. |
| `sre-widget-request-loop` | core | Medium | the portal stopped a widget's request loop: the widget kept sending requests that changed their own parameters, and shows stale data until it is fixed. |
| `sre-volume-filling` | core | High | a volume is at least 80 percent full and is not yet full; growing it now is a planned change. |
| `sre-volume-almost-full` | core | Critical | a volume is at least 90 percent full; writes fail soon after. |
| `sre-clickhouse-disk-headroom` | core | Critical | the telemetry database's disk is about to fill, which stops ingestion. |
| `sre-session-relay-metering-dropped` | core | Critical | billing records are being lost. |
| `sre-session-relay-creditstate-missing` | core | Critical | without credit state a suspension cannot be enforced, so billing control is lost. |
| `sre-session-relay-creditstate-corrupt` | core | Critical | an owner whose credit entry is corrupt cannot be suspended or credited correctly, so billing control is lost. |
| `sre-session-relay-creditstate-unhealthy` | core | Critical | a relay pod is refusing new sessions, a user-facing outage in progress. |
| `sre-session-relay-silent` | core, needs sessionRelay.enabled | Critical | the relay sends no heartbeat, so it is down or cannot report, and session billing stops. |
| `sre-session-relay-permissions-unhealthy` | core, needs sessionRelay.enabled | Critical | a relay pod has not known for more than 2 minutes which tenants may use a provider outside the cluster (log lines event relay.permissions.unhealthy, reason too_old or never_read); sessions end with 4405, new ones get 503 |
| `sre-session-relay-permissions-corrupt` | core, needs sessionRelay.enabled | High | the relay found permission entries without a tenant uid (metric relay.permissions.corrupt_entries) |
| `cmp-slo-api-p95` | core | Medium | the latency objective is missed over 1h; users are slower, not blocked. |
| `cmp-slo-api-error-ratio` | core | High | users are getting failed requests above the objective over 1h. |
| `cmp-slo-metrics-overflow` | core | Low | the SLI metrics under-count until the cap is raised; hygiene of the measurement, not of the service. |
| `sre-rbac-denied-burst` | extended | Low | a burst of permission-denied responses, mostly users or tools hitting a boundary; informational. |
| `sre-snowplow-credential-refused` | extended | Medium | an upstream (the API server or another service) refuses snowplow on background work; a missing permission or a stale credential to fix within a day. |
| `sre-upstream-timeouts` | extended | Medium | calls between services time out more than usual; a baseline-relative signal to look at within a day. |
| `sre-volume-resize-issue` | extended | Low | a resize waiting for a restart or stuck; the volume keeps working. |
| `sre-krateo-external-resource-failure` | extended | Medium | providers fail on their external resources far above normal; a baseline-relative signal. |
| `sre-kubernetes-warning-burst` | extended | Low | far more warnings than usual; a pointer to look, not an incident by itself. |
| `sre-kubernetes-events-missing` | core or extended (0.1.138, "An event the platform makes by itself") | Medium | no event of the platform's own regular Job has been stored for 30 minutes: the events stopped arriving, so every event-based alert is blind, or the Job is not started any more. |

## `defaultAlerts.containerLogs`: rules that need container logs (0.1.69)

A child cluster's collector runs `otel-collector-daemonset` in `mode: deployment` with
`presets.logsCollection: false` (`tests/fixtures/collector-child-values.yaml`): OTLP only, so container
stdout/stderr lines never reach `otel_logs`. A default rule whose signal is those lines is then wrong: a
`below` rule (`sre-alert-provider-stalled`, which counts `krateo-alert-provider`'s "External resource is up
to date" lines and fires under 5) fires forever, and an `above` rule can never fire.

`defaultAlerts.containerLogs` (default `true`) is the switch. Set it `false` on an install whose collector
does not collect container logs, and every default rule whose signal is container stdout/stderr is not
rendered. Such a rule declares it with `signal: containerLogs` in `defaultAlerts.alerts`; the one gate in
`templates/default-alerts.yaml` reads it, so a new rule needs the marker and nothing else.
`tests/container-logs-gate.py` fails a rule that reads `ResourceAttributes['telemetry.source'] = ''`
without it. An alert that has another source without container logs holds its container-log form under `fromContainerLogs`
(0.1.137): `where`, `evidenceWhere` (0.1.139), `threshold`, `description`, `runbook` and `skipsForeignWorkloads`, each optional, take the place of the entry's
own fields while the switch is `true`; with `false` the entry renders as it stands. No Metric is dropped: none is read only by these rules. Pair `false` with the child collector's
`mode: deployment`.

| rule | tier | class | why |
|---|---|---|---|
| `sre-alert-provider-stalled` | core | container-log | counts the `msg` lines of `krateo-alert-provider`'s stdout, `telemetry.source = ''`; `below` |
| `sre-krateo-composition-reconcile-error` | core | container-log | "Reconciler error" lines of controller-runtime operators' stdout, `telemetry.source = ''` (measured over 7 days: core-provider's CompositionDefinition controller, external-secrets and git-provider; the composition dynamic controllers never emit that line). Until 0.1.73 an OR-arm for the `CannotObserveExternalResource` reason sat here and never matched (those rows are events); it is `sre-krateo-composition-observe-failure` since 0.1.74 |
| `sre-krateo-composition-refused` | core | container-log | the composition controllers' `composition refused` line, `telemetry.source = ''`, the exact `msg` and three values of `reason`, any service name |
| `sre-rest-controller-vendor-5xx` | core | container-log | `rest-dynamic-controller`'s "Cannot observe external resource" stdout line, `telemetry.source = ''` |
| `sre-rest-controller-vendor-5xx-persistent` | core | container-log | the same line, `telemetry.source = ''` |
| `sre-app-panic` | core | container-log | panic and traceback text in any container's stdout, `telemetry.source = ''` |
| `sre-app-out-of-memory` | core | container-log | out-of-memory text in any container's stdout, `telemetry.source = ''` |
| `sre-assistant-crashed` | core | container-log | the node collector's mark `krateo.not_stored` = `not a JSON line` on a line of a container named `kagent`, and that container's `k8s.container.restarts` |
| `sre-certificate-expiry-warning` | core | container-log | TLS text in any container's stdout, `telemetry.source = ''`; a composition controller's line that lists the objects it changed (its own field `changedObjects`, any title) and its line `composition repaired again` are excluded unless they also have the field `error`; cert-manager's routine "Certificate needs renewal" line (`dynamic_source.go`, its own webhook certificate renewing) is excluded, and so is GKE's netd Pod-object dump (`netlink_metrics.go`, "pods are:"); cert-manager's failure lines, netd's own errors and other services' expiry text still count |
| `sre-gateway-config-rejected` | core | container-log | the controller's `ADS: ACK ERROR` JSON line, `telemetry.source = ''`, the exact `msg` |
| `sre-gateway-config-skipped` | core | container-log | the controller's `ADS: CONFIG WARNING` JSON line, `telemetry.source = ''`, the exact `msg` |
| `sre-incident-checks-unknown` | core | container-log | `incident-provider`'s own `reason=ChecksUnknown` stdout line, whose fields filelog leaves in `Body`; no `telemetry.source` predicate, classified by its signal, so the guard cannot see it and the marker is set by hand |
| `sre-check-scripts-namespace-differs` | core | container-log | the node collector's own mark `krateo.not_stored` = `namespace not configured` on a container's line (`telemetry.source = ''`) |
| `sre-alert-refused` | core | container-log | alert-provider's own `[reconciler] Alert NAME refused: WHY` line (any service name: ServiceName is the instance label, so a hashed release name would blind the alert), `telemetry.source = ''`, with a 24 h look-back gate |
| `sre-audit-export-failing` | core | container-log | a program's `audit records are not reaching the OTLP endpoint` line newer than its `audit records reach the OTLP endpoint again` line, the lines of one pod paired by the pod's name, per signal; or `otel export/sdk error` with an address ending in `/v1/logs`; or `audit records were not delivered before the process exited` with `notDelivered` above 0, from the containers of core-provider and the composition controllers; or a plain line `DATE TIME ...` about a request given up (`Post ".../v1/logs": CAUSE` and the other wordings below) from the image `rest-dynamic-controller` (`container.image.name`); `telemetry.source = ''`, any service name |
| `sre-audit-queue-not-sent` | core | both | a gate on `otel_metrics_sum` (a counter series of `krateo.audit.queue.not_sent` rose in the last 24 h) in both cases; with container logs also the queue's own shutdown message, without them the record `audit.gap` in `krateo_audit` (0.1.139, `fromContainerLogs`); the rows counted are any log rows |
| `sre-audit-records-waiting`, `sre-audit-program-metrics-stopped` | core | stand-in | render only while the switch is `false` (`gate: withoutContainerLogs`, 0.1.139): gates on stored metrics, in place of the programs' own lines |
| `sre-audit-retention-too-short` | core | gate | the schema Job's own line, `telemetry.source = ''`, container `apply`, the start of the line; the rows counted are any log rows. Without container logs nothing takes its place; with the schema applier off it is left out (`gate: schemaApplier`) |
| `sre-security-reads-not-recorded`, `sre-security-reads-expiry-too-short` | core | not a container-log rule | `default.security_reads_check` only, so they render in both cases; the rows counted are any log rows (`gate: securityLogReads`) |
| `sre-llm-usage-not-accepted`, `sre-llm-usage-record-refused` | core | gate | the fixed lines of krateo-llm-usage-writer, `telemetry.source = ''`, the exact `msg` and `component`; the rows counted are any log rows |
| `sre-kyverno-requests-dropped` | core | gate | one line of Kyverno's admission or background controller, `telemetry.source = ''`, one namespace; the rows counted are any log rows but a control plane's and the usage collector's |
| `sre-kyverno-queue-long` | core | gate | a gate on `otel_metrics_gauge` (Kyverno's own reading); the rows counted are any log rows but a control plane's and the usage collector's. Marked `containerLogs`: not rendered without container logs |
| `sre-control-plane-rollback-repeated` | core | gate | one line of the container `syncer`, `telemetry.source = ''`, per namespace; the rows counted are any log rows but a control plane's and the usage collector's |
| `sre-usage-not-written` | core | gate | the fixed line of cmp-usage-collector, `telemetry.source = ''`, the exact `level`, `logger` and `msg`, per `tenant`; the rows counted are any log rows but a control plane's and the usage collector's |
| `sre-usage-window-lost` | core | gate | two fixed lines of cmp-usage-collector, `telemetry.source = ''`, the exact `logger` and `msg`; the rows counted are any log rows but a control plane's and the usage collector's |
| `sre-collector-audit-records-lost`, `sre-collector-losing-data`, `sre-collector-queue-filling` | core | both | a gate on `otel_metrics_sum` (a counter series rose in the last 24 h) or, for the queue, on `otel_metrics_gauge`: the collectors' own readings, stored with and without container logs, so the alerts render in both cases with the same condition (0.1.139, `fromContainerLogs`); the rows counted are any log rows. Only `evidenceWhere` differs: a container line, or without container logs a log row in the same five minutes as a reading of a collector's queue |
| `sre-export-records-not-delivered` | core | gate | a gate on `otel_metrics_sum` (the export collector's own count) and on that pod's own lines, `telemetry.source = ''`, containers `queue-file-check` and `otel-collector-export`; the rows counted are any log rows. Marked `containerLogs`: not rendered without container logs |
| `sre-snowplow-register-filling`, `sre-snowplow-register-full` | core | gate | a gate on `otel_metrics_gauge` (snowplow's own readings); the rows counted are any log rows. Marked `containerLogs`: not rendered without container logs |
| `sre-snowplow-memory-full` | core | gate | snowplow's line `cache.memory.full`, `telemetry.source = ''`, the exact `msg`, any service name, and a gate on `otel_metrics_sum`; the rows counted are any log rows |
| `sre-snowplow-object-not-refreshed` | core | container-log | snowplow's line `cache.store.repair_unsupported`, `telemetry.source = ''`, the exact `msg`, any service name |
| `sre-snowplow-watch-quiet` | core | gate | a gate on `otel_metrics_gauge` and `otel_metrics_sum` (snowplow's own readings); the rows counted are any log rows. Marked `containerLogs`: not rendered without container logs |
| `sre-snowplow-api-server-unreachable` | core | gate | a gate on `otel_metrics_sum` and `otel_metrics_gauge` (snowplow's own readings); the rows counted are any log rows. Marked `containerLogs`: not rendered without container logs |
| `sre-rbac-denied-burst` | extended | container-log | permission-denied text in any container's stdout (`403 Forbidden` too, a refused pass of a controller counted once, 0.1.130, and with other words in front, 0.1.139), and snowplow's `err` object with status 403 from a user's request (`work_origin` `customer`, 0.1.75), `telemetry.source = ''` |
| `sre-upstream-timeouts` | extended | container-log | timeout, refused and `DNS lookup failed` text in any container's stdout, and snowplow's `err` object with status 504 or 429 (0.1.73), `telemetry.source = ''` |
| `sre-snowplow-credential-refused` | extended | container-log | snowplow's `err` object with status 401 or 403 and `err.deny_by` `apiserver` on a non-`customer` `work_origin` (0.1.76), without the message `prewarm.engine.seed.expected_deny` (0.1.120); or the message `prewarm.seed_loopback_token_unavailable` with an `err` text that begins `authn returned 401: ` or `authn returned 403: ` (0.1.120); no `telemetry.source` predicate |
| `sre-telemetry-pipeline-stalled` | core | not | counts every log row of any source (k8s-objects and OTLP included), not container lines; `below 100` |
| `sre-jwt-in-telemetry` | core | not | a redaction detector over every log row and attribute, whatever its source; it stays where logs exist |
| `sre-krateo-provider-connection-failure`, `sre-krateo-composition-observe-failure` | core | both | container logs where they are collected, events where they are not (0.1.137, `fromContainerLogs`): they render in both cases |
| the 14 core event rules (`sre-pod-crashloop` to `sre-loadbalancer-failure`) and the 4 extended event rules (`sre-volume-resize-issue`, `sre-krateo-external-resource-failure`, `sre-kubernetes-warning-burst`, `sre-kubernetes-events-missing`, which is core where the maintenance-window sync runs) | core, extended | not | `telemetry.source = 'k8s-events'`, written by the k8s-events collector, not read from a container |
| `sre-krateo-composition-release-lost` | core | not | `telemetry.source = 'k8s-events'` |
| `sre-krateo-composition-objects-shared` | core | not | a metric the composition controllers send over OTLP |
| `sre-krateo-definition-not-ready`, `-stuck-converging`, `-converging-too-long`, `-waiting-for-controller` | core | not | `telemetry.source = 'k8s-objects'` |
| `sre-jwt-in-traces`, `sre-credential-header-in-traces` | core | not | traces |
| `sre-container-not-ready`, `sre-platform-part-down`, `sre-clickhouse-disk-headroom`, `cmp-slo-api-p95`, `cmp-slo-api-error-ratio`, `cmp-slo-metrics-overflow` | core | not | metrics |

With `false` the default render drops 8 core rules (40 -> 32), and 11 with `extended` (47 -> 36).

## Whose lines an alert reads (0.1.137)

An alert that looks for one program's own log line names the program whose lines it reads, and the namespace where only one counts. The same
text can stand in many places: a program of another platform on the same cluster, a record that an application sends over OTLP. In
`defaultAlerts.alerts` the condition is written as a token, which `templates/default-alerts.yaml` fills in:

| token | what it says |
|---|---|
| `%COLLECTED_LINE%` | the row is a line the node collector read from a container's log file. Such a row has no `ScopeName`, a record sent over OTLP has one; it does not carry `krateo.identity.unverified`; it is not dated more than 5 minutes ahead of now, so it cannot stay the newest line |
| `%API_ROW%` | the row is one that the cluster collector made from the Kubernetes API, an event or a CompositionDefinition: it has no `ScopeName`, it is not a line of a log file, and it does not carry `krateo.identity.unverified` |
| `%SEEN_LATELY%` | the event was last seen at most 900 seconds before the collector read it, or carries no time that can be read (above, "Event alerts judge by when the event was last seen") |
| `%OWN_PROBE%`, `%OWN_USAGE_WRITER%`, `%OWN_COMPOSITION_CONTROLLER%` | the container that writes the line. The charts fix its name, while `ServiceName` is the name of the release |
| `%OWN_AUTHN%` | authn's container. Its name follows the release's name, so `authn` counts as a whole word in it, and so does the pod's label `helm.sh/chart` |
| `%OWN_KYVERNO%` | Kyverno's admission or background controller: the container `kyverno`, the container `controller` in a pod of the background controller, or the pod's label `app.kubernetes.io/component` |
| `%OWN_CONTROL_PLANE%` | the container `syncer` of a virtual cluster's control plane |
| `%OWN_USAGE_COLLECTOR%` | the usage collector's container `child-reader`, or the pod's label `app.kubernetes.io/name` with `cmp-usage-collector` |
| `%LOG_NAMESPACE%` | the namespace in the path of the log file. The certificate alerts judge an address per namespace, and a refused composition is left out of `sre-krateo-composition-observe-failure` only beside the error lines of its own controller |

`sre-alert-provider-stalled` counts the lines of one namespace: `defaultAlerts.alertProvider.namespace`, empty for the release's own. Set it when
krateo-alert-provider runs in another namespace, or the alert fires for good.

The alerts that search any program's lines for a text (`sre-app-panic`, `sre-upstream-timeouts` and others) have no such condition: they have no one program to name.
The queries in the runbooks leave the condition out, so a query can also list rows the alert does not count.

Condition: the lines the node collector reads from the log files arrive in `otel_logs` with an empty `ScopeName`. The node collector charts otel-collector-daemonset 0.1.69 and 0.1.70 store them so. A collector that
gives them a name of its own would silence these alerts, so check it before you use another node collector or version.

Limit: container lines that reach `otel_logs` by another way than the node collector's file reader do not count for these alerts, for example lines that an agent or a log shipper sends over OTLP. This
concerns a platform that collects its container logs with such an agent. Krateo's own programs write these lines to their container's log. Some also send records over OTLP (audit records, and with
`OTEL_LOGS_ENABLED` core-provider and its composition controllers send every line too); that is a copy, the line in the container's log stays.
A collector release that gives the event rows a scope name would silence the alerts on events and objects: `tests/definition-row-collector-kind.py` reads the rows of the real
collector and fails then, and `sre-kubernetes-events-missing` fires on a platform.
`tests/alert-line-source-docker.py` runs every one of them with its program's lines, with the same lines from elsewhere, and without the condition.

## Customising the alert set (0.1.98)

`defaultAlerts.alerts` is the curated default set, and it is a list. Helm replaces a list wholesale, so a
values file that sets `defaultAlerts.alerts` to add one alert drops every default and keeps only what it
lists, with no error. Two keys are the supported way to change the set:

- `defaultAlerts.extraAlerts`: a list of alerts with exactly the shape of an `alerts` entry, added to the
  defaults. They are rendered by the same template, so a tier, a `signal: containerLogs`, a `%NOT_PAUSED%`
  in the `where`, a `metricRef` and every check on the threshold and the runbook apply to them as to a
  default, and they carry the same `krateo.io/defaults-set` label.
- `defaultAlerts.disabled`: a list of default alert names to leave out of the render.

```yaml
defaultAlerts:
  disabled: [sre-pod-crashloop]
  extraAlerts:
    - name: team-payments-errors
      displayName: Payments errors
      where: "ServiceName = 'payments' AND SeverityText = 'ERROR'"
      threshold: 10
      thresholdType: above
      interval: 5m
```

The render fails, naming the entry, when an `extraAlerts` name is a default alert's (also a disabled one:
use a new name) or is listed twice, and when a `disabled` name matches no default alert. The last one is
deliberate: a name that silently did nothing would read as an alert that is switched off when it is not.
`disabled` applies to the default set only, so naming an `extraAlerts` entry there fails as well: remove it
from `extraAlerts`. The refusals run when `defaultAlerts.enabled` is true. Both keys are declared in
`values.schema.json`, `extraAlerts` with the same item schema as `alerts` (`$defs/defaultAlert`).
`tests/default-alerts-customise.py` holds all of it, including that the default render is unchanged.

Every Alert the chart ships carries the annotation `observability.krateo.io/about-composition: "false"` (0.1.119): the
composition controller stamps its labels on every object a chart brings, and the portal reads the annotation to tell an
alert about the platform from one about the composition. An `extraAlerts` entry gets no such annotation; its optional
`metadataAnnotations` (strings) are its only ones, and on a shipped entry they win over the chart's.

**Rows that are not the cause.** Many default alerts ask a question about other rows, for example whether a counter rose. While the answer is yes, HyperDX counts every log row of the
interval, so the rows shown with the alert and the workloads in them say nothing about the fault; the query in the runbook does. These alerts carry the annotation
`observability.krateo.io/records: context` (0.1.138), for programs that read the rows. Set it on an entry of `extraAlerts` with such a condition too, and never on one that picks its own
rows. `hack/check-alert-records-mark.py` checks the shipped ones.

## Metric alerts that open an incident (0.1.142)

An alert that counts log lines or spans always opens an incident. A metric alert does so only with `opensIncident: true`, which the template renders as `spec.opensIncident`. It needs alert-provider
0.2.110; an older Alert CRD drops the field, and the alert is then the `ALERT` state and the notification, as without it.

- **One incident for each group.** With `groupBy` every group in `ALERT` has its own (a claim, a pod); without it the alert has one. While a group's incident is open it takes every further firing of that
  group, so there are never two open ones for the same alert and group. alert-provider opens at most 20 new ones per pass, and none for more than 50 groups of an alert.
- **`OK` does not close it.** A person closes it, once the alert is `OK`. If it is closed while the alert still fires, the next evaluation opens a new one.
- **The evidence is the rule, the group and its value**, because a metric has no rows to show. Where an assistant analyses incidents, each new one is one analysis.
- **When this is switched on while an alert is already in `ALERT`**, its incident opens at one of the next evaluations.
- **Maintenance windows** do not hold back the ones about disks and the session relay (`maintenancePolicy: Ignore`): a planned step that fills a disk opens an incident. They hold back `sre-platform-part-down`, whose ordinary cause is a planned update; a part that is still down opens its incident after the window.

The field is refused at render time on an alert that is not a metric alert. An entry of `extraAlerts` takes it too. To let one of the alerts that do not set it open incidents, put its name in `disabled` and
a copy with `opensIncident: true` under a new name in `extraAlerts`; to stop one that does, the same with a copy that leaves the field out.

The question for each metric alert: does a person have to act on this alert, does no other alert open an incident for the same cause, and can that person end it?

| alert | opens incidents | why |
|---|---|---|
| `sre-clickhouse-disk-headroom` | yes, one | the store stops taking data when the disk is full; a person makes room |
| `sre-volume-almost-full` | yes, one per claim | writes fail soon; a person makes room or enlarges the claim. For ClickHouse's own claim both this one and the one above can open an incident |
| `sre-platform-part-down` | yes, one per part | sign-in, the portal or a gateway has no available pod, so nobody can use it. One alert per part, whatever the number of its pods; an alert about the cause (a crash, an image) can open one beside it |
| `sre-session-relay-metering-dropped` | yes, one | session time that is not billed; the alert is `OK` again after 15 minutes, and the gap stays until a person bills it |
| `sre-session-relay-creditstate-missing` | yes, one | no owner can be suspended until a person restores the credit state |
| `sre-session-relay-creditstate-corrupt` | yes, one | an owner cannot be suspended until a person corrects the entry at its source |
| `sre-session-relay-creditstate-unhealthy` | yes, one per pod | users cannot start sessions. A credit state that is only out of date raises neither of the two above, so this one is needed; with one of them it opens beside theirs |
| `sre-session-relay-permissions-corrupt` | yes, one | a permission that was withdrawn still stands until a person corrects the entry |
| `sre-volume-filling` | no | the early step before `sre-volume-almost-full`, which opens the incident for the same claim. A claim can stay above 80 percent on purpose, and its incident could then not be ended |
| `sre-container-not-ready` | no | one group per container of each pod: a node that is lost would open dozens, and a replaced pod is a new group. A crash, a failed image pull, a pod without a node and a lost node have log alerts that open one incident each. A container that runs and stays unready is a notification only, unless it leaves a part of `defaultAlerts.platformParts` without an available pod (`sre-platform-part-down`) |
| `sre-krateo-composition-objects-shared` | no | nothing is broken yet; the group is a controller and not the composition, and the state can last until a chart is released |
| `sre-gateway-config-rejected-metric`, `sre-gateway-config-skipped-metric` | no | `sre-gateway-config-rejected` and `sre-gateway-config-skipped` open the incident for the same event, with the row that names the policy |
| `cmp-slo-api-p95` | no | slower, not blocked; the value goes up and down by the hour with the load, and no single act ends it |
| `cmp-slo-api-error-ratio` | no | at little traffic one failed request in an hour is above 0.001, so an incident would often have nothing left to do |
| `cmp-slo-metrics-overflow` | no | Low: the measurement, not the service |

`tests/default-alerts-customise.py` holds this list: a new metric alert without a decision fails it.

## A part of the platform is down (0.1.142)

`sre-platform-part-down` is one entry that renders one alert for each entry of `defaultAlerts.platformParts`, named `sre-platform-part-down-<name>`. The defaults are the Deployments of the Krateo installer that
everybody needs: sign-in (`authn`), the portal (`frontend`) and its API (`snowplow`), and the gateways: the agents' (`krateo-agent-gateway`),
the one of the platform's own pages (`krateo-agent-gateway-platform`) and the one in front of the portal (`krateo-gateway`, with the installer's `ingress` feature). The gateway controller names a Deployment
after its Gateway, so a Gateway with a name of its own needs that name in the list.

- **What it reads.** `k8s.deployment.available`, the Deployment's own count of available pods, which otel-collector-deployment reports every 30 seconds. It fires when the last reading of ten 1-minute windows
  in a row is below 1. A pod that runs and is not ready is not available, and neither is one that was never made.
- **One available pod keeps it quiet**: a lost node, a crash or an update that leaves another replica serving is no alarm. An update of a Deployment with one replica is none either, unless it takes longer than
  10 minutes without an available pod.
- **What it cannot see.** A Deployment that is deleted, renamed or not installed has no readings, and no reading never fires. If it was deleted while the alert fired, the alert becomes `OK` and the part is
  still gone. A wrong `deployment` in the list is just as quiet: the query below finds it. Only Deployments are read: a StatefulSet has another metric.
- **A part that is available and fails every request is not down for this alert.** It counts pods that pass their readiness check, not answers.
- **A pod that crashes again and again can stay quiet.** One minute whose last reading finds it ready restarts the ten minutes. `sre-pod-crashloop` reports the crashes.
- **A start of the whole platform** (a cluster that was switched off, all nodes new) can take a part longer than 10 minutes, and then its incident opens although nothing is broken. Before a planned stop or
  start, declare a [maintenance window](maintenance-windows.md) that ends after the last part is up.
- **One store, one cluster.** The rule selects by namespace and Deployment. If two clusters write to the same store, a healthy `authn` of one hides the other's. The collector charts set no cluster name. Where
  yours add `k8s.cluster.name` to the readings, put the entry into `extraAlerts` under a name of its own with `k8s.cluster.name` among its `labels`, and the default in `disabled`.
- **A Deployment scaled to 0 fires**, also when that was on purpose: take it out of the list, or put `sre-platform-part-down-<name>` in `disabled`.

```yaml
defaultAlerts:
  platformParts:            # replaces the default list: write every part you want
    - {name: sign-in, title: Sign-in, deployment: authn}
    - {name: shop, title: The shop, deployment: web, namespace: shop}     # namespace: default the release's own
```

`[]` renders none, and so does `sre-platform-part-down` in `disabled`. To leave out one part alone, name its alert: `disabled: [sre-platform-part-down-gateway-platform]`. A name that is not in the list is refused.

Which parts report: one row for each Deployment of the default list, `1` with readings in the last 10 minutes, `0` without (not installed, another name, or no metrics arrive). Put your own names and namespace in.

```sql
SELECT arrayJoin(['authn', 'frontend', 'snowplow', 'krateo-agent-gateway', 'krateo-agent-gateway-platform', 'krateo-gateway']) AS deployment,
       deployment IN (SELECT ResourceAttributes['k8s.deployment.name'] FROM default.otel_metrics_gauge
                      WHERE MetricName = 'k8s.deployment.available' AND ResourceAttributes['k8s.namespace.name'] = 'krateo-system'
                        AND TimeUnix > now() - INTERVAL 10 MINUTE) AS has_readings
```

An installation with its own `defaultAlerts.alerts` list has the alert only if that list has the entry, with `perPlatformPart: true`.
`tests/platform-part-down-docker.py` runs the rendered rules over made-up readings, and `tests/runbook-queries-docker.py` runs the query above.

## What a threshold means

`above N` is **`count >= N`**, not `count > N`. Read from the running HyperDX build (2.35.0,
`packages/api/build/tasks/checkAlerts/index.js`):

```js
ABOVE -> value >= threshold        ABOVE_EXCLUSIVE -> value > threshold
BELOW -> value <  threshold        BELOW_OR_EQUAL  -> value <= threshold
```

So **`threshold: 0` with `above` is unconditionally true** and fires on an empty result. The first
version of this catalogue shipped 15 such alerts. Every one went `ALERT` on a cluster where the
condition was not occurring, and each firing alert opened a `TroubleshootingReport` — 3 reports
became 18 within minutes.

Verified by A/B on a live cluster rather than by reading: two alerts with a clause matching zero
rows, identical but for the threshold — **0 fired, 1 stayed OK** — and a third with threshold 1 over
a clause matching 2,538 rows fired correctly.

A threshold is therefore **the smallest count that should fire**. `1` means "any occurrence".

## How HyperDX evaluates an alert (0.1.115)

HyperDX looks at an alert **once per full interval**, aligned to the clock, and not in between (`packages/api/src/tasks/checkAlerts/index.ts`, `shouldSkipAlertCheck`). An interval of `1d` is therefore
looked at once a day, at midnight UTC: a line written just after it is seen up to a day later. Until 0.1.115 the two gateway log alerts and their metric variants had `interval: 1d` for that very reason
(the line is written once, so a long window was chosen) and were evaluated only at midnight. Keep an interval at 1h or below unless there is a reason: a state that must outlive a one-off line is held by
a look-back gate in the `where` (a subquery over the last 86400 seconds, as `sre-gateway-config-rejected`, `sre-gateway-config-skipped` and `sre-alert-refused` do, and `krateo-store-backup`'s stale alert,
inverted), with a short interval.

## `evidenceWhere`: what proves an alert's own stream is collected (0.1.115)

An Alert that reads OK may be one nobody is measuring: when collection stops, an `above` rule reads the empty window as 0. alert-provider therefore closes the incident of a recovered alert only when data arrived in every 15-minute piece of the recovery time (at most the last hour), and it asks for rows that match `spec.evidenceWhere`, never for the alert's own `where` (no matching rows is the healthy case there). The log table holds several streams that arrive by different ways: container logs through the node collectors, Kubernetes events and object states through the deployment collector, OTLP logs straight from programs. With no `evidenceWhere` every row counts, so events that still arrive would vouch for container logs that have stopped. Every rule with `signal: containerLogs` therefore renders `evidenceWhere: ResourceAttributes['telemetry.source'] = ''` (the filelog stream); an entry may set its own, and a metric alert has none (its evidence is the points of its own metric; alert-provider refuses the field there). `tests/container-logs-gate.py` checks the render. **The limit:** if only ONE node's collector fails, the other nodes' rows still match, and an incident may close. An alert-provider whose CRD does not have the field prunes it and closes nothing on this account, so there is no floor.

## Reading an Alert's state

alert-provider writes these four fields on each `Alert`'s `.status`. They answer different
questions, and two of them are easy to confuse:

| field | what it means | moves when |
|---|---|---|
| `state` | HyperDX's raw state: `OK`, `ALERT` or `PENDING`. Empty means not evaluated yet | every read |
| `stateSince` | when `state` last **changed** to its current value (a `lastTransitionTime`) | only when a read finds a different `state`, never on a re-read |
| `stateObservedAt` | when the provider last **observed a change** of the state (or first set the field). Until alert-provider#140 shipped (after 0.2.88) it was stamped on every read, as a heartbeat | only when a read finds a different `state` or the field is empty |
| `okSince` | when the alert last turned `OK`; unset while it is anything else | on the transition to `OK` |

- **"Firing since"** is `stateSince` on an `ALERT` alert. `stateObservedAt` is not a firing time:
  with the current alert-provider it moves with `stateSince`, apart from an alert that was `ALERT` or
  `PENDING` before `stateSince` existed.
- For an `OK` alert, `stateSince` equals `okSince`.
- **Empty `stateSince` means unknown, never now.** An alert that was already `ALERT` or `PENDING`
  when its cluster upgraded to an alert-provider with the field (0.2.83, PR #119) has an empty
  `stateSince` until its next transition, because the provider never saw when that state began.
- **A stale `stateObservedAt` no longer means the provider stopped.** Since alert-provider#140 a
  quiet pass writes nothing, so an alert that has been `OK` for a month has a month-old stamp.
  `Ready` stays as the last pass left it, too. The provider's liveness is the alert
  `sre-alert-provider-stalled` (below). An older alert-provider still stamps every pass, so there
  both readings of the field hold.

The field exists from alert-provider 0.2.83 (charts `alert-provider` and `alert-provider-crds`). A
cluster on an older release has no `stateSince` at all.

### `sre-alert-provider-stalled`: liveness from the logs

alert-provider has no status field, metric or span that exists on every pass and nothing else.
`status.stateObservedAt` was one until it stopped being a heartbeat. Its `reconcile` spans are kept
by tail sampling only when the pass acted (104 an hour on a production cluster, against 1,980 passes), and its
metrics are the container's (`container.cpu.time`, `k8s.pod.uptime`), which say the process lives,
not that it evaluates. What every pass does leave, written before and regardless of any status write,
is provider-runtime's INFO line `External resource is up to date`, one per Alert per pass.

The `where` pins `ServiceName = 'krateo-alert-provider'` (and, from 0.1.137, its namespace, `defaultAlerts.alertProvider.namespace`) because 81 services log the same sentence
(every generated REST controller; alert-provider is 1,980 of the 17,221 rows an hour on a production cluster).
Measured on a production cluster over 7 days: 331,491 rows, 671 complete 15-minute windows, **lowest window
462, highest 495** (33 Alerts at one pass a minute is 495), none empty. `below 5`: one Alert alone
is 15 a window, so the alert fires on a stall, a restart loop, or HyperDX refusing every pass, and
stays quiet on any real count.

Limits: it reads a provider-runtime log message, so a provider-runtime release that renames or
silences that line makes it fire; `tests/alert-provider-stalled-docker.py` pins the sentence in a
replay, and the runbook names the line. A `below` alert also fires when the rows cannot arrive, the
log pipeline included, so it fires together with `sre-telemetry-pipeline-stalled` then. The
runbook says to start there.

## Threshold calibration

Non-zero thresholds were checked against the share of **673 fifteen-minute windows** each would be
ALERTing in. They are written as N+1 against the measured `> N`, which is not pedantry — the
boundary case is where the difference lives:

| alert | threshold | % of windows firing |
|---|---|---|
| `sre-probe-failing` | >= 6 | 3.1%  (at `>= 5` it is 3.3%) |
| `sre-volume-attach-failure` | >= 4 | 0.6%  (**at `>= 3` it is 9.4%** — a 15x difference) |
| `sre-krateo-provider-connection-failure` (until 0.1.136) | >= 11 | 1.6% |
| `sre-rest-controller-vendor-5xx` | >= 20, 2 windows in a row | 3 of 678 windows ALERT (0.4%), all in one outage |
| `sre-rest-controller-vendor-5xx-persistent` | >= 4, 4 windows in a row | 1 of 678 windows ALERT (0.1%), the same outage |
| `sre-telemetry-pipeline-stalled` | < 100 | 0.0%  (observed floor: 67,081 rows/window) |

`below` is exclusive, so the dead-man's switch reads correctly as "fewer than 100 rows".

Where measurement contradicted the draft, the draft changed: `sre-loadbalancer-failure` was written
at 5, measured at max 3 per window, and would have fired in 0% of windows while a LoadBalancer
delete was failing continuously — hiding a leaking billed cloud resource. It fires on any
occurrence.

## What is deliberately not covered

Saturation — CPU, memory, disk and PV percentages, node capacity, certificate **days
remaining**. The Alert CRD counts rows in a logs source and has no way to address a metric, so
none of it can be expressed as a LOG alert, and writing it as a log search would produce exactly
the always-OK alerts rule 1 is about.

**Update:** [alert-troubleshooter#34](https://github.com/krateo-platformops/alert-troubleshooter/issues/34)
(*Metric as a custom resource + metricRef on Alert*) is **CLOSED**, and the Alert CRD now carries
`metricRef` and `labels`. So saturation is no longer blocked on a design — it needs a `Metric` CR
per quantity, and there are **zero** `Metric` resources on a production cluster, so the metric path is
unexercised rather than unavailable. `sre-clickhouse-disk-headroom` (0.1.30) is the first metric
alert: the minimum of `k8s.volume.available` on the ClickHouse claim, below 3 GiB. It needs
`otel-collector-daemonset` 0.1.19 for `k8s.volume.*`, and `alert-provider` 0.2.61, whose `labels`
match resource attributes. With an older `alert-provider` the claim filter matches no points, and a
`below` alert fired on the empty window (not from alert-provider 0.2.90, see below). See installer#393.

**Source since 0.1.60.** It reads `ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes` instead,
ClickHouse's own figure for the filesystem its data is on (Metric `clickhouse-disk-available`),
scraped from its Prometheus port by `otel-collector-daemonset` 0.1.39 or later. The kubelet is no longer
needed, so a cluster without kubelet access (a child) has the alert too. The threshold, interval and
runbook are unchanged, and there is no claim label to pin. Two consequences: the collector must be
rolled to 0.1.39 **before** this chart (with alert-provider older than 0.2.90 the metric does not
exist yet and the alert fires on the empty window; see "No data" below).

**Sustained low (0.1.66, corrected in 0.1.122).** ClickHouse reports one sample of 0 when it restarts: on a
production cluster the metric read 0 at 21:12:30Z on 2026-11-29 (a pod roll) and at 08:48:07Z the same day, and 7.3-7.5 GiB
in every other sample of the 24 hours (1441 samples), a reading a minute (`scrape_interval` 60 s). HyperDX reads a gauge as
each series' **last reading in an interval** (measured on 2.46.0, 24 December: `last_value(Value)` per series and interval in
`renderChartConfig.ts`), not as the highest or lowest reading in it, so neither `min` nor `max` over a window ever looked at
the readings inside it. Until 0.1.121 the alert was `max` over 15 minutes and its text claimed that it fired only when even the
highest sample in the window was below 3 GiB; in fact a restart's zero that was the last reading of a window fired it. Since
0.1.122 it is interval 5m with `consecutiveWindows: 2`: it fires when the last reading of each of two 5-minute windows in a
row is below 3 GiB (about 10 minutes). The restart's zero is followed by an ordinary reading in the same window, so it cannot
be the last reading of two windows. A window with no reading is no data: it does not fire and it restarts the count (HyperDX
skips an interval without data). Zeros are not filtered out: a truly full disk reports about 0 and fires after two windows.
**Trade-off:** a disk that fills suddenly is seen up to about 10 minutes later; a slow fill is detected at the same point as
before. `tests/disk-headroom-alert-docker.py` holds the controls (one 0 among 7 GiB samples, wherever it falls, does not fire;
the same fixture read over one window fires; a fill that has lasted 6 minutes does).

**No data, since 0.1.72.** A window with no points does not fire the alert. HyperDX has no no-data
option: its alert checker reads a window with no rows as the value 0 and compares that with the
threshold, so a plain `below 3 GiB` fired as CRITICAL on every new tenant child cluster, 8 to 10
minutes after creation, until the first scrape arrived (cleared by about 15 minutes). Absent data is no
evidence about the disk. alert-provider **0.2.90** pushes a metric `below` rule as its shortfall
(`threshold - value`, fires above 0), which an empty window does not exceed, while a full disk, which
reports about 0, still fires (the spec here is unchanged). With an older alert-provider the alert
still fires on the empty window, so the chart declares `krateo.io/requires-alert-provider` (`>= 0.2.90`; from 0.1.142 `>= 0.2.110`, for `spec.opensIncident`)
(the same annotation form as `krateo.io/requires-core-provider`; the installer's floors check reads it at
pin time), and this chart cannot be pinned with an older alert-provider. Cost: ClickHouse not answering its metrics port no longer fires this
alert by itself; a ClickHouse pod that is not Ready raises `sre-container-not-ready`.

`below` rules over metrics, audited at 0.1.72: `sre-clickhouse-disk-headroom` and
`sre-container-not-ready` (grouped, `k8s.container.ready`, below 1 for 5 consecutive windows) are the
two, both core, none in the extended tier, and both are covered. The row-count `below` rules
(`sre-telemetry-pipeline-stalled`, `sre-alert-provider-stalled`, `sre-kubernetes-events-missing`) count
rows, where an empty window is a true 0 and the intended signal, so they are not turned around. No
`above` rule is affected: an empty window reads 0, which is not above a positive threshold.

`sre-jwt-in-telemetry` carries `observability.krateo.io/analysis: human` from 0.1.30: its incident
goes to a person with no RCA, so no agent reads the leaked row.

## Cost

Each firing alert starts a model-driven RCA and opens a `TroubleshootingReport`, **one per
alert** (observed: 3 firing alerts, exactly 3 reports). `AlertTroubleshooter`'s
`reportCooldown` bounds re-runs per alert, not the fan-out across alerts.

## Naming

Entries are prefixed `sre-` because Helm will not adopt a resource it does not already own: an
entry reusing the name of an alert someone hand-applied fails the upgrade outright with an
ownership error. A draft of this set did exactly that against a hand-applied CR on a live
cluster.

The SLO set (`cmp-slo-*` and its Metrics `slo-span-*`, 0.1.52) is the one deliberate exception: it
keeps the names of the SLO objects proven on a production cluster on 2026-11-10, so those CRs are adopted rather
than recreated.
See the next section for the adoption step.

## SLO objects (0.1.52)

The CMP API objectives, as two Metrics and three core Alerts, each evaluated over the last hour:

| object | what it reads | fires when |
|---|---|---|
| Metric `slo-span-calls` | `traces.span.metrics.calls` (sum, DELTA) from the spanmetrics connector | |
| Metric `slo-span-duration` | `traces.span.metrics.duration` (histogram, ms, buckets 25 ms to 10 s) | |
| Alert `cmp-slo-api-p95` | p95 of `slo-span-duration`, `service.name` = snowplow | at least 500 ms |
| Alert `cmp-slo-api-error-ratio` | sum of `slo-span-calls` with `krateo.sli.error` = "true" (5xx or no response; 4xx is not a failure) over the sum of all of snowplow's, a `ratio` alert | a share of at least 0.001 |
| Alert `cmp-slo-metrics-overflow` | sum of `slo-span-calls` rows with `otel.metric.overflow` = "true" | at least 1 row: the SLIs above under-count without going NO DATA |

**Source.** The specs are the CMP team's SLO generator output, the same objects that were proven on
a production cluster on 2026-11-10 (applied there by hand). The chart is now their only source, at the CMP
team's request. The output is committed as
[`tests/fixtures/slo-objects-render.yaml`](../tests/fixtures/slo-objects-render.yaml), with the
generator commit in its header, and `tests/slo-defaults.py` (entry `slo-defaults` of `hack/static-checks.yaml`) fails when
the chart's rendered specs differ from it in any field, value or JSON type. A change to a target or a
description is made in the generator and in `values.yaml` together, and the fixture is refreshed from
the generator. displayName and description are the generator's text.

**Needs:**

- **alert-provider 0.2.68** for these five: `spec.description` (0.2.68's rename), `metricRef` and
  `aggregation: p95` (0.2.51), `ratio` (0.2.58). The chart as a whole already needs 0.2.69, for
  `runbook` (0.1.40), so the chart's minimum doesn't move.
- **otel-collector-daemonset 0.1.26**: the spanmetrics connector that emits both metrics, with the
  bucket bounds the descriptions name.
- **`krateo.sli.error`, computed in the collector, not stamped by snowplow or the frontend.**
  otel-collector-daemonset's `transform/slo-error` processor, ahead of the spanmetrics connector, sets
  `"true"` when `http.response.status_code >= 500`, or when there is no status code and the span status is
  ERROR, otherwise `"false"`. Without it the error ratio's numerator is empty and the alert reads 0.

They are core. They stay silent while the API meets its objectives, and on a cluster with no snowplow
traffic: HyperDX evaluates an empty window as 0, and all three are `above`. They don't open incidents:
alert-provider marks a metric alert without `opensIncident` as `OpensIncidents=False` (`AggregatedValue`); why these do not set it: [Metric alerts that open an incident](#metric-alerts-that-open-an-incident-01142).

**Labels.** The chart's standard three, like every other default: `app.kubernetes.io/managed-by`, which is
the release's own (`{{ .Release.Service }}`, so `Helm`), `app.kubernetes.io/part-of: krateo-observability`
and `krateo.io/defaults-set: krateo-observability`. The last one is how to select the chart's default
Alerts and Metrics: `kubectl get alerts,metrics -A -l krateo.io/defaults-set=krateo-observability`.
Before 0.1.71 `managed-by` read `krateo-observability-defaults`; Helm 4's uninstall deletes only objects
whose `managed-by` is exactly `Helm` (with the release's annotations), so the old value would have left
every default Alert and Metric behind. The label stays on the objects: Helm's three-way merge removes a
label the chart stops rendering, and Helm 4 rejects that too. The extra label the hand-applied objects
carry on a production cluster is not rendered: nothing selects on it.

### Adoption on a production cluster

On a production cluster the five already exist, applied with `kubectl apply` and carrying no Helm ownership. The
chart renders them under the same names on purpose: an adopted CR is patched in place, so
alert-provider keeps its `status.hyperdxAlertId` and the HyperDX alert it points to. A recreated CR
would get a new HyperDX alert. Demo, and any new cluster, has none of them, so there they are created.

**Pre-check (read-only).** Run before the roll. Each line should show an empty `managed-by` and
`release`, `generation=1`, and, for the Alerts, a `hyperdxAlertId`. Note the ids, to compare after,
and the `labels` (the extra label the hand apply added shows there).

```sh
kubectl -n krateo-system get \
  alerts.observability.krateo.io/cmp-slo-api-p95 \
  alerts.observability.krateo.io/cmp-slo-api-error-ratio \
  alerts.observability.krateo.io/cmp-slo-metrics-overflow \
  metrics.observability.krateo.io/slo-span-calls \
  metrics.observability.krateo.io/slo-span-duration \
  -o jsonpath='{range .items[*]}{.kind}/{.metadata.name}{"\t"}managed-by={.metadata.labels.app\.kubernetes\.io/managed-by}{"\t"}release={.metadata.annotations.meta\.helm\.sh/release-name}/{.metadata.annotations.meta\.helm\.sh/release-namespace}{"\t"}generation={.metadata.generation}{"\t"}hyperdxAlertId={.status.hyperdxAlertId}{"\t"}labels={.metadata.labels}{"\n"}{end}'
helm get metadata krateo-observability -n krateo-system
```

A `release` naming anything but `krateo-observability/krateo-system` means another release owns the
object: stop, and find out which.

**Why a plain upgrade would fail.** Helm 3 refuses to put a resource that exists in the cluster but
not in the release's previous manifest into the release, unless it already carries Helm's ownership
metadata: `<kind> "<name>" in namespace "krateo-system" exists and cannot be imported into the current
release: invalid ownership metadata`. The check is `checkOwnership` in Helm's
`pkg/action/validate.go` (the same in v3.19.0 and v3.20.2), and it needs all three of:

- label `app.kubernetes.io/managed-by` equal to exactly `Helm`;
- annotation `meta.helm.sh/release-name` equal to the release name, `krateo-observability`;
- annotation `meta.helm.sh/release-namespace` equal to the release namespace, `krateo-system`.

Helm skips that check only with `TakeOwnership` (`helm upgrade --take-ownership`, Helm 3.17 and
later), when it adopts whatever exists.

**On a production cluster the composition controller adopts them itself.** krateo-observability is installed
and upgraded there by the composition-dynamic-controller (2.13.105 on 2026-11-16, built with plumbing
v1.80.0 and Helm v3.20.2), and it passes `TakeOwnership: true` on install, reconcile and upgrade
(core-provider `go/composition-dynamic-controller/internal/composition/composition.go`). Its reconcile
also treats a live object that the stored manifest lacks as last applied in its rendered form
(plumbing `helm/v3/reconcile.go`), and three-way merges it to the render, so the live object takes
the chart's spec. So the roll to 0.1.52 needs no manual step there. plumbing's envtest exercises that
adoption (`reconcile_test.go`: a live object missing from the stored manifest is patched to the
rendered value) with an object that already carries Helm's ownership metadata. The unowned case on
a production cluster was read from the source: the dry-run render passes `TakeOwnership` through (`config.go`).

**A plain `helm upgrade` adopts without writing the spec.** Measured on kind on 2026-11-17 with Helm
v3.20.2, both with `--take-ownership` and after the ownership step below: the upgrade puts the
hand-applied Alert into the release, but leaves its spec as it was (`generation` 1, the old
`displayName` and `description`), and the next upgrade only adds Helm's ownership metadata. Helm
patches from the object it last applied, and for an adopted object that is the render itself, so a
later upgrade writes a field only when the chart changes it. Today no cluster upgraded by plain Helm
has these objects: they were hand-applied on a production cluster only.

**The one-time ownership step**, needed only where the upgrade runs without `TakeOwnership` (a plain
`helm upgrade` by hand, or a controller older than that). Run it once, right before the upgrade. It
is harmless on a production cluster too, if you'd rather not depend on the controller's flag:

```sh
kubectl -n krateo-system label \
  alerts.observability.krateo.io/cmp-slo-api-p95 \
  alerts.observability.krateo.io/cmp-slo-api-error-ratio \
  alerts.observability.krateo.io/cmp-slo-metrics-overflow \
  metrics.observability.krateo.io/slo-span-calls \
  metrics.observability.krateo.io/slo-span-duration \
  app.kubernetes.io/managed-by=Helm
kubectl -n krateo-system annotate \
  alerts.observability.krateo.io/cmp-slo-api-p95 \
  alerts.observability.krateo.io/cmp-slo-api-error-ratio \
  alerts.observability.krateo.io/cmp-slo-metrics-overflow \
  metrics.observability.krateo.io/slo-span-calls \
  metrics.observability.krateo.io/slo-span-duration \
  meta.helm.sh/release-name=krateo-observability \
  meta.helm.sh/release-namespace=krateo-system
```

`kubectl label` and `annotate` refuse to change a key that's already set to something else, which is
what you want here; don't add `--overwrite`. The `managed-by=Helm` label is what the chart renders too
(from 0.1.71), so it stays; the composition-dynamic-controller re-applies the chart's render, and the
label reads `Helm` throughout, as on every other default alert.

**What the controller's reconcile changes on each live object on a production cluster.** Compared on 2026-11-17
against the chart's render (0.1.55, with a production cluster's values):

- **The three Alerts' `displayName` and `description`.** The objects on a production cluster carry the generator's
  earlier wording, which named internal identifiers; the chart ships the generator's current,
  generic text. Nothing else in their specs changes: metricRef, aggregation, labels, ratio,
  threshold, thresholdType and interval are identical. `metadata.generation` goes from 1 to 2, and
  alert-provider updates the HyperDX alert of the same CR (expected to keep `status.hyperdxAlertId`;
  the post-check confirms it).
- **The two Metrics' specs:** no change.
- **`where: ""`** on the three Alerts, the CRD's default, which the chart doesn't render, stays: an
  adoption deletes nothing it didn't last apply.
- **labels added:** `app.kubernetes.io/part-of: krateo-observability`; `app.kubernetes.io/managed-by`
  (`Helm`, from the upgrade itself and from the chart's render alike), and
  `krateo.io/defaults-set: krateo-observability`; the controller's `krateo.io/composition-*` labels (`composition-id`,
  `composition-installed-version`, and the rest, as on the default alerts).
- **annotations added:** `meta.helm.sh/release-name: krateo-observability`,
  `meta.helm.sh/release-namespace: krateo-system`, and the controller's `krateo.io/traceparent`.
- **kept:** the hand apply's extra label, `kubectl.kubernetes.io/last-applied-configuration`, the
  finalizer `observability.krateo.io/hyperdx-cleanup` and the status. Helm's merge removes only keys
  the release applied before, and it never applied these.

After the roll, re-run the pre-check. Each object should name `krateo-observability/krateo-system`, and
each Alert's `hyperdxAlertId` should be unchanged. To drop the hand apply's leftovers (optional,
nothing selects on them), remove the extra label the pre-check showed, with
`kubectl -n krateo-system label <the five objects> <that-label-key>-`, and the last-applied annotation:

```sh
kubectl -n krateo-system annotate \
  alerts.observability.krateo.io/cmp-slo-api-p95 \
  alerts.observability.krateo.io/cmp-slo-api-error-ratio \
  alerts.observability.krateo.io/cmp-slo-metrics-overflow \
  metrics.observability.krateo.io/slo-span-calls \
  metrics.observability.krateo.io/slo-span-duration \
  kubectl.kubernetes.io/last-applied-configuration-
```

From then on, change these through the chart (or a composition's `defaultAlerts` values), never with
`kubectl apply`: the next reconcile reverts a hand edit.

**Schema and template changes this needed.** An Alert entry takes `ratio` (`labels`, rendered as
`spec.ratio`; empty labels render `ratio: {}`). `threshold` was cast to an integer, which would have
made 0.001 a 0: a whole number still renders as an integer, a fraction as itself. Its schema type moves
from `integer` to number-or-string. crdgen types a bare `number` as a string in the composition CRD,
and collapses exactly this union to `string`, so in a composition's `spec` a threshold is written
quoted (`"0.001"`). The template renders it as a number and refuses a string that isn't a plain decimal.

## `sre-volume-filling` and `sre-volume-almost-full`: a volume that fills up (0.1.115)

Occasion: a database's volume was 59 percent full and nothing would ever have said so. Every PersistentVolumeClaim the kubelet reports is covered, not only ClickHouse's
(`sre-clickhouse-disk-headroom` stays: it reads ClickHouse's own free bytes and needs no kubelet).

- **Source.** The Metric `volume-used-percent` (`k8s.volume.used_percent`, a gauge): otel-collector-daemonset 0.1.60 makes it on the node from the kubelet's `k8s.volume.capacity` and `k8s.volume.available`
  (docs/configuration.md, "Percent of a claim in use"). One series per claim; the resource attributes are `k8s.namespace.name` and `k8s.persistentvolumeclaim.name`.
- **What the percent means.** The share of the volume that is *not available to the workload*, as the kubelet reports it. It includes the blocks the file system reserves for itself, so it reads slightly higher than `df`:
  the safe side.
- **The alerts.** `sre-volume-filling` (High) above 80 and `sre-volume-almost-full` (Critical) above 90 (`above` is `>=`), interval 15m, aggregation `min`, grouped by namespace and claim. A gauge is read as each claim's last reading in the window (HyperDX), and `min` only combines the claims of one group: a short
  peak (a restore, a compaction) that is over before the window ends does not fire it, a reading that is high when the window ends does. The 80 alert needs the last reading of two windows in a row to be over (`consecutiveWindows: 2`, 30 minutes); the 90 alert needs one.
  A window with no point does not fire (an `above` rule). The thresholds are the two entries' `threshold`: change them with `defaultAlerts.disabled` plus an `extraAlerts` entry (tested in `tests/volume-alerts-render.py`).
- **The runbook** says how to grow a claim, and that a claim an operator owns is changed in the operator's object, not in the claim: CloudNativePG (`spec.storage.size` of the Cluster), ClickHouse (the storage request of the
  `dataVolumeClaimSpec` of the ClickHouseCluster; here through the Installer CR), MongoDB (the storage request of the MongoDB resource). If the storage class does not allow expansion (`allowVolumeExpansion` false) it says to create a
  larger claim and copy, or restore a new instance from backup.
- **A tenant's volumes show up on the main platform, under the host's names.** A customer's claim is a claim of the host cluster (it is synced there under a name the host gave it), so these alerts, and everything else that reads volumes
  per namespace, see it: a platform administrator sees every tenant's claims. The alert and incident text name only the namespace and the claim.
- **A child cluster has no kubelet volume metrics**, so it has none of this.
- Tested by `tests/volume-used-percent-docker.py` (the real collector image: claims at 79, 81 and 91 percent, an emptyDir that must not appear, two claims of one name in two namespaces, a capacity of 0) and
  `tests/volume-alerts-render.py` (what the default install renders).

## `sre-alert-refused`: an Alert that nobody evaluates (0.1.115)

alert-provider refuses an Alert whose spec cannot work (a threshold that is true for every window, a `metricRef` that names no Metric, an aggregation the metric cannot take) and leaves it in phase `Invalid`: it is not pushed to
HyperDX, so it can never fire, and everything looks as if what it watches were healthy. `sre-snowplow-credential-refused` was such an Alert from its first release (threshold 0 with `above`, refused as true for every window), and
no platform ever had it. alert-provider writes ONE log line when it refuses, `[reconciler] Alert NAME refused: WHY`, and does not repeat it while the same refusal stands, so the alert holds a look-back gate over the last 86400 seconds:
Medium, core, container logs, interval 15m. It says: an Alert object exists but nobody evaluates it. After a day it returns to OK although the Alert may be refused still; the phase (`kubectl get alerts -A`) is the truth.
**Not seen:** an Alert stuck in `Pending`, or one whose push to HyperDX fails: those write conditions and other lines, not this one. `tests/alert-refused-docker.py` reads the format string of the line from alert-provider's own source
at a pinned commit, so the sentence is not copied by hand; a change of it fails that test.

## `sre-widget-request-loop`: a widget that kept sending requests (0.1.115)

The portal stops a widget whose response changes its own request again and again (up to 25 changes) and reports ONE span: name `krateo.widget.read.loop`, service `krateo-frontend`, status `ERROR`, no HTTP status (snowplow#1913). Attributes: `krateo.widget.resource`, `krateo.widget.namespace` and `krateo.widget.name` (all three or none: missing when snowplow does not know the widget), `http.route` (always), `krateo.read_loop.params` (a list of up to 8 parameter NAMES, never values) and `krateo.read_loop.changes` (1 to 25). The alert (Medium, core, source traces, interval 15m, above 1) counts those spans. It has no `groupBy` on purpose: the widgets, routes and parameter lists are not bounded, so the parameters are neither a label nor a metric, and the runbook's query groups by route and the widget's three names (an unknown widget shows as `not known`) with count, the most changes and first and last time. A trace is kept only if the sampler keeps it: status `ERROR` is kept by the tail sampler's `error-status` policy (`tests/tailsampling-docker.py`, the case "portal request loop stopped"). The span is excluded from the SLO span metrics (otel-collector-daemonset 0.1.60, `filter/slo-spans`: a guard that did its job is not a failed call, and `docs/SLO.md` lists it with the other exclusions), so this alert is where the loop is seen. **Silent until the portal and snowplow that write the span are installed**, and until the collector is 0.1.60 the SLO metrics still count the span as an error. `tests/widget-request-loop-docker.py` runs the `where` and the runbook query over `otel_traces`; `tests/span-metrics-dimensions-docker.py` proves the span makes no point in either span metric and still reaches the `traces` pipeline.

## The look-back log alerts and the text index (0.1.115)

`sre-gateway-config-rejected`, `sre-gateway-config-skipped`, `sre-alert-refused` and `sre-audit-export-failing` (its authn lines and its 24-hour dropped-records line) hold a look-back over `otel_logs` and are evaluated every 15 minutes. Without help each one reads and JSON-parses the `Body` of a whole day. Each `where` therefore starts with a cheap condition that uses the table's text index (`idx_lower_body`, `lower(Body)`, tokenizer `splitByNonAlpha`): `hasAllTokens(lower(Body), ['ads', 'ack', 'error'])` and so on, one per vocabulary joined by OR, followed by the exact JSON condition, so the answer is the same and ClickHouse skips the granules that cannot hold the line. `tests/log-lookback-cost-docker.py` measures it on the real table definition (read rows, read bytes, duration, memory, before and after, and EXPLAIN); the limit is less than 5 percent of the bytes. `hack/check-alert-thresholds.py` fails a default alert that reads a day of `otel_logs` without `hasAllTokens` or `hasToken`. **An index on an existing installation covers only the parts written since it was added: the result is right either way, only slower on the old parts.** `krateo-store-backup`'s stale alert has the same shape and is left for its 0.1.5.

## `sre-audit-export-failing`: a program whose audit records do not arrive (0.1.115)

A program whose audit records cannot reach the OTLP endpoint used to say nothing: the records of a whole program were missing for days before anyone saw it. From core-provider 2.13.185 (core-provider#998), in core-provider itself
and in every composition controller, the program writes ERROR `audit records are not reaching the OTLP endpoint` (fields `endpoint`, `error`, `since`) when the failure starts and then at most once an hour while it lasts, and INFO
`audit records reach the OTLP endpoint again` (`endpoint`, `since`, `failedExports`) when it ends. The alert (High, core, container logs, interval 15m) fires while a failure line of the last 2 hours is NEWER than the latest recovery line of
the SAME pod, **and only a failure line older than 5 minutes counts (0.1.128)**: the `where` takes the newest recovery line and the newest failure line that is older than 5 minutes (`maxIf`) and keeps those whose failure is newer. The lines of one pod are paired by the pod's name (`k8s.pod.name`), per signal, and lines that name different services or different namespaces stay apart. So a failure and its recovery a few seconds apart never fire, and one instance's recovery does not hide another's failure, and the main platform's recovery does not hide a tenant's (a tenant's platform runs a core-provider of the same name, and its logs land in the same store under another namespace). It is not tied to a service name (the
controllers' names are hashed and other programs may write the same texts later); the sentence alone is matched, and our own rows (`telemetry.source`) are left out. Two hours is longer than the hourly repeat, so a failure that lasts never
lets go, and a failure that has ended without a recovery line (the pod was replaced) clears 2 hours after its last line, **or earlier when the pod is proven gone**: the cluster collector (`otel-collector-deployment`, receiver `k8s_cluster`, the gauge `k8s.pod.phase` every 30 s, one point per pod with `k8s.namespace.name` and `k8s.pod.name`) reported this pod in the last 2 hours, has not reported it in the last 15 minutes, and has reported other pods of the same namespace in those 15 minutes (a replacement that starts more than 10 minutes after the pod it replaces leaves a gap of up to 5 minutes in which nothing holds the alert). Missing readings prove nothing: with no reading of the pod, a cluster collector that is down, or a pod that has no other in its namespace reporting (a customer's platform whose pods carry other names), the failure holds for 2 hours. The readings come from the cluster collector and not from the node agents, which run independently of it. The rows HyperDX shows with the alert are not the cause (it counts every log row while the condition holds); the runbook
carries the query that names service, namespace, endpoint and `since`. **The records written from `since` until the recovery line may not be stored yet; that period has to be named in the audit documents.**
**A second vocabulary (authn 0.84.0, and any program that writes it).** JSON lines `OTLP export failed` (`signal` audit, traces or metrics, `endpoint`, `errorClass`, `failures`, `recordsLost`, `recordsRejected`; at most one a minute while it lasts) and `OTLP export works again` (`downFor`, `recordsLost`, `signal`, `endpoint`). The alert reads both vocabularies: a failure is core-provider's line OR `OTLP export failed` with `signal` = audit, a recovery is core-provider's line OR `OTLP export works again` with `signal` = audit, compared per pod and signal; a failing traces, metrics or logs export does not make it red. The sentence is read from `msg`, or from `message` in a line without `msg` (authn writes `message`); beside it only `signal` is read, so a program that writes the two sentences with other fields or another level counts the same. `audit records dropped: the export queue was full` (`recordsDropped`, `signal` always audit) has no recovery line: the alert is red for 24 hours after the last such line. **The sums in the runbook:** `recordsLost` is the total of the whole outage so far, so the query takes the highest value of each outage (per pod; the one in `works again` is the best) and never adds the lines of one outage together; `recordsDropped` counts since the line before, so those lines ARE added up; `failures` is not interesting; a line written right before a pod ended is real and counts. The numbers are approximate and belong in the audit documents. The metric `authn.audit.export.failed` is not used (it over-counts rejected records until authn 0.85.0). Tests: the failing, recovered, traces-only and dropped cases, and the two sums (an outage with `failed` lines 10, 25, 40 and `works again` 40 says 40, not 115; two `dropped` lines 5 and 7 say 12).

**A third line (0.1.139): `otel export/sdk error`.** A program that sends with the OpenTelemetry SDK's own sender writes it when a request is given up; the cause is in `err`. The sender does not try such a request again and writes nothing when the next one works, so there is no pair to compare: one line whose `err` names an address that ends in `/v1/logs` counts at once, and holds the alert for 24 hours. Lines about `/v1/traces` or `/v1/metrics` do not count. The test uses seven lines as a program wrote them while its collector was replaced.

**A fourth line (0.1.139): `audit records were not delivered before the process exited`.** core-provider and the composition controllers write it when they stop and records are left that no successful export carried; `notDelivered` is the number, an upper bound. There is no recovery line, so one line counts at once and holds the alert for 24 hours. It counts only with `notDelivered` above 0 and only from those containers, in any namespace, because a composition controller runs in the namespace of its definition. The line in the test is made from the program's source. The same case in a program with the shared audit queue, `audit queue: records could not be sent before shutdown`, is read by `sre-audit-queue-not-sent`.

**A fifth line (0.1.139): the plain line of a rest-dynamic-controller.** It sends its audit records with the OpenTelemetry SDK's own sender and sets no error handler, so a request it gives up is only a line Go's log writes. Refused or no route: `2026/12/29 07:30:23 Post "http://.../v1/logs": CAUSE`. No answer: `processor export timeout: retry-able request failure: Post ...` after the date. The collector is busy (429, 502, 503, 504): `processor export timeout: retry-able request failure: body: ...`. A wrong address or another refusal: `failed to send logs to http://.../v1/logs: 404 ...`. Stored in part: `OTLP partial success: ... (3 logs rejected)`. There is no recovery line, so one line counts at once and holds the alert for 24 hours. core-provider writes the same line about its ordinary log export, so the alert counts it only from the image `rest-dynamic-controller`, whose OTLP logs are its audit records and nothing else. The test uses lines as both programs wrote them for the first form; the other forms are made from the sender's source. The runbook's query names the namespace.

**Until core-provider 2.13.185 is installed the programs write neither of the first two lines and the alert stays silent about them;** this is stated here and not as a chart floor, because this chart does not install them. `tests/audit-export-failing-docker.py` runs the `where` in ClickHouse over
failing only (silent for the first 5 minutes, then fires: a failure of seconds that is already over does not open it), failing then recovered, two services with one recovered, a failure line 3 hours old, the same service in two namespaces with one recovered, the hourly repeat, recovered then failed again, the lines on another source, and the pairing by the pod's name.

## `defaultAlerts.foreignWorkloads`: workloads of other platforms that run here (0.1.118)

A customer's platform is a virtual cluster on ours. Its pods are synced into one host namespace and run on our nodes, so a customer's container that crash-loops, or an image that cannot be pulled, raises the same alerts on the host as on the customer's own platform, which raises them for itself. Without a way to tell them apart, the host opens a second alert and a second incident for a problem that is the customer's.

`defaultAlerts.foreignWorkloads` lists those objects. Each entry is `{namespace, name}` and, optionally, `exceptName`: full-match RE2 patterns (write `.*` to mean every one; it is never implied). An event is left out only when its `involvedObject.namespace` AND `involvedObject.name` match the SAME entry and its name does not match that entry's `exceptName`. The namespace alone would hide too much: on a host namespace of a customer the virtual cluster's control plane, its etcd, the etcd snapshots and the edge gateway run beside the customer's synced pods, and if one of them fails the customer's platform is down and cannot say so itself. They keep firing because their names are not in the synced form. A row with no namespace or no name is never left out. The default `[]` renders every `where` and description exactly as before, and an entry without `exceptName` renders as it did before the field existed (tests/foreign-workloads-docker.py compares both).

```yaml
defaultAlerts:
  foreignWorkloads:
    - namespace: "tenant-.+"         # a host namespace where a customer's platform runs
      name: ".+-x-.+-x-.+"           # <name>-x-<namespace>-x-<vcluster>
      exceptName: ".+-x-(krateo-system|kyverno|cert-manager)-x-.+"   # our own programs inside the customer's platform
```

**A long list.** The rule (`where`) of each alert always holds every entry. The description names the entries as long as it fits, with the runbook, in the 4,096 characters
HyperDX takes; past that it gives their number (0.1.130).

**How long the list may be (0.1.133).** HyperDX refuses a condition of more than 10,000 characters, and an alert it refuses does not exist there. So the chart refuses to
render when the list makes the condition of an alert longer than 9,000 characters, and names the alert. Entries with the same `name` and the same `exceptName` share one
term in the condition: another namespace adds only the length of its pattern, and several hundred of them fit. An entry with a `name` or an `exceptName` of its own adds about 300
characters, so about 16 of those fit; since 0.1.139 about 15, because `sre-pod-oomkilled` holds the list twice, for events and for the metrics of containers. An entry whose namespace pattern contains `(?` or `\Q` always has a term of its own. One pattern for all customers
(`tenant-.+`) needs one entry.

**`exceptName`.** The customer's own workloads are left out completely. The programs WE run inside the customer's platform (the platform's namespace, kyverno, certificate and secret operators) are not: nobody would notice if the alerting there is what fails. RE2 has no negative lookahead, so the exception is a field of its own: an event whose name matches `exceptName` is kept even when namespace and name match. An empty `exceptName` is refused (it is not read as "matches nothing"), and it needs `name`, which is required anyway. No names of ours are in the chart's defaults.

**The name form.** vcluster 0.37.9 (the version the self-service blueprint pins) names a synced object `SafeConcatName(name, "x", namespace, "x", vcluster)` (`pkg/util/translate/single_namespace.go`, `SingleNamespaceHostName`): the three joined with `-x-`, so the inner namespace sits between the two `-x-`. A result over 63 characters is cut to its first 52 characters, then `-` and the first 10 hex digits of the SHA-256 of the full name (`SafeConcatName` in `pkg/util/translate/translate.go`; a `.` and `-` that meet at the cut become `-`). **A cut name that no longer shows both `-x-` does not match the entry, so its alert stays: this is on purpose,** because nothing in such a name says which namespace it came from, and a pod of ours there must not be hidden by mistake. A cut name that still shows both `-x-` is judged by the namespace inside it, like any other. The events carry the object's name and namespace only; vcluster's labels (`vcluster.loft.sh/namespace`) are not on them, so the name is all there is to read.

| alert | filtered | why |
|---|---|---|
| `sre-pod-crashloop`, `sre-pod-oomkilled`, `sre-image-pull-failure`, `sre-probe-failing`, `sre-job-failed` | yes | a workload's own fault, read from its events; for `sre-pod-oomkilled` the metrics of a container are filtered by the same patterns |
| `sre-pod-evicted` | yes | the node pressure behind it is `sre-node-resource-pressure`, which stays complete |
| `sre-kubernetes-warning-burst` | yes | counts every Warning event, so a customer's fault would raise it |
| `sre-container-not-ready` | no | a metric alert: its `labels` match a value, not a pattern, so it cannot take the filter |
| `sre-pod-unschedulable`, `sre-pod-sandbox-failure` | no | the cause is often the platform's capacity or node |
| `sre-app-panic`, `sre-app-out-of-memory` | no | read container logs; a customer's platform does not collect them by default (`containerLogs` false), so nobody else would see these |
| `sre-assistant-crashed` | no | an assistant is one of the platform's own programs, also in a customer's platform. A customer's own container named `kagent` counts too |
| `sre-volume-attach-failure` | only some rows | a foreign pod that waits for a Secret or ConfigMap that does not exist is the customer's own fault: its `FailedMount` rows whose message is the kubelet's `MountVolume.SetUp failed for volume "v" : secret "x" not found` (or `configmap`) are left out, and so is the kubelet's grouped row `Unable to attach or mount volumes: unmounted volumes=[...] ...` (it names the volumes, not the cause) but only when the same pod (namespace, name, uid) also has such a "not found" row in the last 25 minutes; a volume that merely hangs gives that grouped row alone, and it counts. `FailedAttachVolume`, every other mount error and every row of a namespace no entry matches keep counting. What remains: a foreign pod with a missing Secret AND a hanging volume at the same time is noticed only once the Secret is there. Wording read from kubernetes v1.32.2 (`pkg/volume/util/operationexecutor`, `pkg/kubelet/kubelet.go`, `pkg/kubelet/volumemanager`); confirmed on a real node. Done with `skipsForeignWorkloadsWhere` (an SQL condition that narrows what is left out) and `skipsForeignWorkloadsNote` (the words in the description) |
| `sre-krateo-provider-connection-failure`, `sre-krateo-composition-observe-failure` | yes, where they read container logs (0.1.137) | a customer's own controllers can run on this cluster. The patterns are matched against the namespace and the name of the pod that wrote the line, from the path of its log file |
| the node, storage (other than the above), load balancer, the other Krateo alerts, telemetry, gateway, SLO and security alerts | no | not a workload's own fault |

**Silence is not health.** When the list is not empty, the description of each filtered alert says so and names the entries.

## Alerts that a customer order used to set off (0.1.117)

An ordinary customer order set two alerts to ALERT on the platform, and a third gap hid a certificate that never arrives.

- **`sre-volume-attach-failure`** counted FailedMount and FailedAttachVolume event updates, at least 4 in 15 minutes. A pod that mounts a certificate Secret which does not exist yet retries at once, and the kubelet patches the same event for each retry, so a normal start gave 5 updates within seconds. It now fires when the same event has been repeating for 10 minutes: `lastTimestamp - firstTimestamp >= 600 s` and the event was updated in the last 6 minutes (client-go keeps firstTimestamp when it patches, and when the event expired and is created again; events.k8s.io events are read through eventTime and series.lastObservedTime). A pod that waits for ever fires within about 12 minutes and stays on while its event is updated; one that heals after a minute never fires. Limits: a kubelet restart starts the span again; more than 10 different messages in 10 minutes for one pod make client-go combine them into one new event, so the span starts at the combining. Tested by `tests/customer-order-alerts-docker.py`.
- **`sre-gateway-config-skipped`** now counts a warning only when its `message[].key` starts with `policy/`, `backend/`, `route/`, `route_group/`, `tcp_route/`, `udp_route/` or `model_route/`: the objects that can carry a protection (a route has inline policies, JWKS, header and credential rules). `listener/` and `bind/` are left out. The warning "TLS certificate is invalid: ..." belongs to a listener (agentgateway crates/agentgateway/src/types/agent_xds.rs, `server_tls_config_from_proto`) and was written seconds before a new customer's certificate existed; the alert then stayed on for a day. Left out as well: a listener's mTLS warnings (the platform uses none). A route skipped as a whole is a refusal and shows in `sre-gateway-config-rejected`; a listener that never gets its certificate shows in `sre-certificate-not-served`. `sre-gateway-config-skipped-metric` cannot read the key, so it ships off (`defaultAlerts.gates.gatewayWarningsMetric`).
- **Dropped copies for the external export** are not lost data: `sre-collector-losing-data` and `sre-collector-audit-records-lost` leave out the exporters `otlp_grpc/export`, `otlp_grpc/export-audit` and `otlp/export` (the audit alert never counted them with the default `auditExporters`; the exclusion keeps it so), and `sre-collector-export-copies-dropped` (Low) is red for the last hour of a drop, with a runbook that says the store is not affected. `tests/export-copy-names-render.py` reads the exporter names from the rendered collector configs, so a rename turns it red.
  From otel-collector-daemonset 0.1.74, otel-collector-deployment 0.3.42 and otel-collector-tailsampling 0.1.33 on, a copy is sent again for at most 120 seconds before it counts as dropped. The runbook says so (0.1.140).
- **Records the export did not deliver** (`sre-export-records-not-delivered`, 0.1.140, Medium) is the next step on the same way: the export collector took the records, or refused them
  at its entrance, and the outside destination does not have them. It reads the counter that otel-collector-export 0.1.10 sends to the store when `selfTelemetry.endpoint` is set
  ([export](export.md), "Metrics to alert on"), per process and series, and two lines of that pod about its queue on disk. It is red for an hour after the last rise. A refused copy can
  arrive after all when its sender repeats it; when the sender does not, it counts the copy too, and `sre-collector-export-copies-dropped` is red as well.
  Without `selfTelemetry.endpoint` the count is not read, and OK says nothing about the deliveries. An entry of your own with the same question in `defaultAlerts.extraAlerts` can go. Tested by `tests/collector-loss-window-docker.py`
  (readings and lines of known ages) and `tests/export-loss-counters-docker.py` (the real collectors).
- **The certificate probe alerts** read krateo-certificate-probe's lines (off by default, a run every 6 hours): `sre-certificate-expires-soon` (14 days), `sre-certificate-expires-very-soon` (3 days), `sre-certificate-wrong-name-or-chain`, `sre-certificate-not-served` (the last two runs of an address both failed) and `sre-certificate-probe-not-running` (the last run failed, or none for 13 hours; only where the probe ran in the last 6 days or `defaultAlerts.certificateProbe.expected` is true; it reads run lines only from the probe's namespace, `defaultAlerts.certificateProbe.namespace`, empty = the release namespace, so a customer's copied run line cannot keep it green). They differ from `sre-certificate-expiry-warning`, which reads text that other programs log about a certificate; these read what the address really serves. Each holds the latest state per address within `defaultAlerts.certificateProbe.maxAgeHours` (13 by default, a bit more than two probe intervals; at most 144), so it returns to OK at the next run after a fix. `sre-certificate-not-served` reads the last two lines of an address whatever their age, within 6 days, so a daily schedule works; its limit is that a removed address stays red until its two failed lines are 6 days old.
- **The CA alerts** (`sre-certificate-authority-expires-soon` at 60 days, `sre-certificate-authority-expires-very-soon` at 21 days or already ended, `sre-certificate-authority-not-readable`) read the lines `krateo.certificate.probe.authority` that krateo-certificate-probe writes for each certificate in the ConfigMaps of its `authorities` list. They are off by default (`defaultAlerts.gates.certificateAuthorities`): turn them on together with that list, before TLS is switched on for ClickHouse (docs/clickhouse-tls.md). The state is the latest line of each certificate within `defaultAlerts.certificateProbe.maxAgeHours`. A certificate with `used: false` (no server sends a chain it verifies; the old one while a CA is being changed) never raises the two expiry alerts, and `used` left out (no server was read in that run) counts as used. They read the probe's own namespace only. The first two have `Ignore` as their maintenance policy: a calendar fact is never downtime. The certificate alerts above also cover the servers named in `serverAddresses`.
- **The authn alerts** (`sre-authn-not-running`, `sre-authn-signing-key-changed`, both High) read the line `authn is running` that every authn pod writes when it is ready and then once an hour, with its text in the field `message`. They are off by default (`defaultAlerts.gates.authnRunningLine`): turn them on once the installed authn writes the line, because without it the first one fires for ever. They read one namespace, `defaultAlerts.authn.namespace` (empty = the release's), so a customer platform's authn neither keeps them quiet nor raises them. The first counts the newest line of any pod, and waits until container logs of the namespace arrived in at least 12 ten-minute pieces of the last 130 minutes, so neither a new installation nor a stopped log collection raises it; the collector's own alerts cover the latter. The second compares public thumbprints, not the key's ID (`kid`), which is a setting. A planned key change raises it too, and it ends 24 hours after the change once all pods agree. A thumbprint of the last 24 hours is new when authn did not show it just before them, so a change back to the former key counts as well. On a new platform one thumbprint raises nothing. After a week without the line there is nothing to compare with.
- **The authn certificate alerts** (0.1.137, off by default, `defaultAlerts.gates.authnCertificateTimeouts`; authn 0.108.0 or later) tell of sign-ins that failed because the cluster's signer gave authn no client certificate in time. `sre-authn-certificates-not-issued` (High): sign-ins waited in vain and no authn pod got a single certificate in the last 9 minutes. `sre-authn-certificates-delayed` (Medium): the same while some pod did get certificates, so the signer works and is behind. The line's field `issued_last_minute` speaks of one pod only, so the counters of all pods decide between the two, and the two are never on together. From 0.1.138 both ask in the same words whether somebody waited in vain: the line, or a rise of the timeouts, in rows of authn's namespace or without any namespace. So one of the two fires whenever such a wait is seen; HyperDX asks them one after the other, so around a change both can show for a moment. Without authn's metrics nobody can tell the cases apart: then only the High one fires, for an ordinary rush too (until 0.1.137 the Medium one did). Rows without a namespace also count when they come from another authn in the same store. After the counters were away for more than 30 minutes, certificates from before their first new reading are not seen, so an ordinary rush can set off the High one for up to 9 minutes. If neither the line nor the counters arrive, both are silent. They read timeouts from 7.5 to 1.5 minutes ago, because authn sends its counters every 30 seconds. A signer that stops under load raises the Medium one first and the High one up to 9 minutes later. "Nobody" also covers a signer that signs too late: authn waits about 40 seconds for people and 10 for programs, so in a quiet hour with programs only, a delay of 15 seconds is enough for the High one. Neither sees that the Kubernetes API server does not answer, or that a request is refused, denied or fails: authn then answers 500 and writes no such line. They read the namespace `defaultAlerts.authn.namespace` like the two alerts above. Tested by `tests/authn-certificate-alerts-docker.py` with made-up rows in authn's format.
- **`sre-authn-sign-in-errors`** (0.1.138, Medium; authn 0.110.0 or later, whose metrics name authn's own addresses) fires when authn answered at least 5 requests to one sign-in address with 500 in 15 minutes and none with 200, over all authn pods. It compares instead of counting: an address where some succeed does not fire it. 401, 499 and 503 do not count. An older authn is left out by its `service.version`. Without authn's metrics it is silent, and OK also comes when nobody tries to sign in. It reads the namespace `defaultAlerts.authn.namespace`, and rows without one, also when they come from another authn in the same store: a sign-in that worked there keeps it silent. Tested by `tests/authn-sign-in-errors-docker.py` with made-up rows in authn's format.
- **The nightly review alerts** (0.1.138, off by default, `defaultAlerts.gates.nightlyReview`, both Medium) read the line a nightly review writes at its end, `[run] Completed: ...` or `[run] PartiallyCompleted: ...`, in one namespace (`defaultAlerts.nightlyReview.namespace`, empty = the release's) and from the container `review`. Turn them on after the first review has written that line, and only where a review runs every night. `sre-nightly-review-partial` judges the newest review: it fires when `degraded=[...]` names a source that `defaultAlerts.nightlyReview.expectedMissing` does not, and also when that list is empty or cannot be read. `expectedMissing` is empty by default: an installation without the assistants' database login adds `kagent-sessions` and `agent-analysis`, and takes both out again when the login comes. Check the review's value `config.clickhouseUrl` before you turn the alerts on: while it is empty, `clickhouse` is missing every night. `sre-nightly-review-not-running` fires when no review has finished for 27 hours. A review started by hand writes the same line, so it can hide a missed night.
- **`sre-check-scripts-namespace-differs`** (0.1.138, Medium; otel-collector-daemonset 0.1.72 or later) fires when a pod with the name of a check or repair script ran in a namespace that the node collector's `scriptOutput.namespaces` does not hold. Its output was not stored. Most likely incident-provider's `checks.namespace` and that list differ; set both from one place. One row is one line of output, so the runbook's query counts the pods. It is silent for a script that prints nothing, and OK only says that no such pod wrote anything lately. A pod that merely has such a name fires it too. Tested by `tests/alert-line-source-docker.py`.
- **`sre-assistant-crashed`** (0.1.138, High) fires when a container named `kagent` wrote a crash report or was restarted in the last hour. `sre-app-panic` and `sre-app-out-of-memory` leave `autopilot`, `agentiko` and `incident-agent` out by name, because their lines quote other programs' errors; this alert reads the node collector's mark for a line that is not JSON (otel-collector-daemonset 0.1.73), not what an assistant says. The two leave the marked rows out, so from that version on one crash does not set off this one and them. With an older collector the crash report is not seen here, restarts are counted without it, and a crash text still counts in the two, except for the programs they leave out by name; a container that keeps crashing also sets off `sre-pod-crashloop`. The restarts are compared with the last value from before that hour, up to a day old, so a restart while the collector was away counts, and an older pod with earlier restarts fires once when its readings begin. Every restart counts, also one after a failed health check. It doesn't see a pod that is replaced instead of restarted, a process that is stopped while its container goes on, or a crash report written as JSON. Until otel-collector-daemonset 0.1.73 only the restarts count here. Tested by `tests/assistant-crash-alert-docker.py` with made-up rows.
- **The retention alert** (`sre-audit-retention-too-short`, 0.1.139, Medium) reads the line of the schema Job about the limit of `krateo_audit` and of `krateo_security_logs`. It fires for `too short` and for `not as expected` (a limit in another form); `too long` and `missing` stand in the log only, because nothing is deleted too early. It fires at once, with the first upgrade, on every installation whose table was made with a shorter limit, for example 365 or 730 days. After the repair it goes quiet up to 49 hours later. It needs container logs, the schema applier (`gate: schemaApplier`) and, for `krateo_audit`, `auditPage.enabled`. See [audit-retention](audit-retention.md).

## `sre-gateway-config-*`: a gateway that silently does without part of its configuration (0.1.114)

The agentgateway controller hands each proxy its configuration over xDS. When it leaves something out it writes one JSON warn line, `{"msg":"ADS: CONFIG WARNING","component":"krtxds",
"message":[{"key":"policy/backend/<namespace>/<name>:...","warn":"...; skipping"}]}`; when a proxy refuses a whole configuration, `"ADS: ACK ERROR"`. The policy still shows Accepted and
Attached, so the line is the only trace of a guard that is not there. Four alerts: `sre-gateway-config-rejected` (High) and `sre-gateway-config-skipped` (Medium) count the exact `msg`
over the last day, behind a look-back gate, every 15 minutes (0.1.115; until then `interval: 1d`, which HyperDX evaluates once a day at midnight UTC, see "How HyperDX evaluates an alert"); `sre-gateway-config-rejected-metric` and `sre-gateway-config-skipped-metric` read a rise of the controller's `agentgateway_xds_rejects_total` / `agentgateway_xds_warnings_total`
over 15 minutes (the controller is scraped from otel-collector-daemonset 0.1.58). `agentgateway_xds_warnings_total` is read from the controller's /metrics under exactly that name; `agentgateway_xds_rejects_total` is known from the source only, so `sre-gateway-config-rejected-metric` ships OFF (`defaultAlerts.gates.gatewayRejectsMetric`) until it is captured: an alert on a name that never appears sits at OK. A counter is missing until it first counts, which is not an error. In `ADS: ACK ERROR` the field `message` is a list of `{key, error}` or a plain text; with a text the policy cannot be named, the incident still opens and the runbook points to the Gateway's Warning events.

**The line is written once, and an Alert cannot be held in ALERT by silence.** The log alerts hold their state with a look-back gate (a subquery that counts the exact line of the last 86400 seconds), so one line keeps the Alert
firing for a day and it returns to OK a day after the line, whether or not the policy was repaired; a metric alert is a rise over 15 minutes and clears faster. What stays is the Incident a log Alert opens (open until a person or a fix closes it, and covering the Alert's later firings for
`config.incidentCoverWindow`, 24 h); it carries the matched row, which names the policy. The two `-metric` alerts do not set `opensIncident`, so they are the notification only. A state that
holds until repaired would need an alert-provider feature, or the Warning Events `AgentGatewayConfigWarning` / `AgentGatewayNackError` on the Gateway as a durable source.

The `where` is the exact `msg`, not a text match, so HyperDX's own query text echoed into another service's log never counts. Tested by `tests/gateway-config-alerts-docker.py`. The real
v1.8.1 console lines the masking tests use are in `tests/fixtures/gateway-console-lines-v1.8.1.txt`.

## `sre-credential-header-in-traces` (0.1.38)

`sre-jwt-in-traces` matches JWT-shaped **values**, so it can't see an opaque bearer token or a session
cookie. This alert matches the **key** instead: any span or span-event attribute whose key contains
`authorization` or `cookie`, case-insensitive (`http.header.Authorization`,
`http.request.header.authorization`, `proxy-authorization`, `…cookie`, `set-cookie`). otel-collector-daemonset
0.1.24 deletes those keys at the node agent whatever their value, so a match means the redaction failed or
a sender bypassed the node agents. The motivating case: upstream kagent tools copy the raw Authorization
header into spans when tracing is on. On a production cluster, 0 matching spans in the 7 days to 2026-11-09; the same
query found `http.route` keys on 83,084 spans in one day, so it reads the keys. Like the JWT detectors, it's
labelled `observability.krateo.io/analysis: human`, so no agent reads the leaked span.

## `sre-probe-failing` and rolls (0.1.32)

Every pod logs one readiness failure as it starts, so before 0.1.32 each installer roll fired this
alert and started an RCA: 17 of the 26 active 15-minute windows on a production cluster in the 7 days to
2026-11-07, all of them rolls. It now counts a probe event only once Kubernetes has repeated it at least
3 times (`object.count >= 3`), meaning a probe that kept failing for about 30 seconds or more. Over the
same week that leaves 1 firing window: snowplow unready for 2 minutes, with 25 repeats.

## Readiness moves to `sre-container-not-ready` (0.1.35)

`sre-probe-failing` counted readiness and liveness events together in 15-minute windows. Readiness
was nearly all of it: in the 7 days to 2026-11-09 on a production cluster, 160 of the 161 repeated probe events
and all 5 firing windows. Each window was a short dip: snowplow unready for about 2 minutes in three
rolls, about a dozen krateo-system and sre-* test pods unready together at 03:53–03:58 on 2026-11-08,
and the CMP team's deliberate test. A count of events can't tell a 2-minute dip in a roll from a container
that stays out of its Service, and it can't name the container.

`sre-container-not-ready` watches the readiness metric instead, one series per namespace, pod and
container (`groupBy`, alert-provider 0.2.64). It fires when a container's last readiness reading in a 1-minute window
is below 1 for 5 consecutive windows (`consecutiveWindows: 5`), and HyperDX's `Group:` line
names the container. A window with no points restarts the count, so a deleted pod stops counting
rather than firing. Over the same 7 days it would have fired once, for the CMP team's test pod (10 minutes
unready), and never for a roll.

Two things make the metric usable, both from otel-collector-deployment 0.3.15:

- **Job pods are dropped.** A finished Job pod reports ready 0 for as long as it exists. Before
  0.3.15 that gave 895 five-minute unready runs in 7 days, all Job pods (audit-worm seal and verify,
  hyperdx-key-bootstrap). The collector now drops `k8s.container.ready` for pods with a
  `k8s.job.name`.
- **Check pods are dropped** (0.3.16). incident-provider's check pods in `krateo-incident-checks` are
  bare run-to-completion pods, not Jobs: a new one every 30–60s, each with a single ready-0 point.
  They could never fire the alert, but one was nearly always in the current window, so the alert sat
  in `PENDING` on a healthy cluster. The collector drops their readiness by the pod label
  `app.kubernetes.io/component=incident-check`. A stuck check pod is still caught by the image-pull,
  unschedulable and crashloop alerts.
- **30s collection.** A 1-minute window holds two points, so one late scrape doesn't leave an empty
  window that restarts the count.

`sre-probe-failing` now matches only liveness and startup probe events (`NOT startsWith(message,
'Readiness probe')`), which in that week was 1 event and 0 firing windows. A failing liveness probe
restarts the container rather than leaving it unready, so the readiness metric wouldn't show it.

## `sre-krateo-composition-reconcile-error` and rolls (0.1.33)

controller-runtime logs "Reconciler error" for two errors it retries by itself: a reconcile cut short
by shutdown (`context canceled`) and an optimistic-lock conflict (`the object has been modified`).
core-provider logs both whenever it restarts. On a production cluster they were every match in the 2 days to
2026-11-07, firing the alert on 4 installer rolls. Config Connector's 516 matches in 4 days were
conflicts it re-queues too. 0.1.33 excludes both messages, in `err` or `error`. Over the same 4 days
what still fires is a CompositionDefinition stuck waiting for its compositions to delete, in 10 windows.

## `sre-krateo-composition-reconcile-error` and console-format lines (0.1.101)

Tenant child clusters (vcluster) run a syncer container that logs in zap console format: tab-separated text
(`time`, `ERROR`, `controller/controller.go:494`, `Reconciler error`) with a JSON object trailing. The 0.1.33
exclusions read the `err` and `error` keys with `JSONExtractString`, which returns an empty string for a Body that is not
one JSON document, so they never applied to these lines. Over 60 minutes about 270 rows an hour from 3 tenant child
clusters, every one an optimistic-concurrency conflict (`the object has been modified`), kept the alert firing.

Both exclusions now test `if(isValidJSON(Body), concat(err, error), Body)`. A JSON line is judged by the same two
fields as before, so nothing changes for it; a console line is judged by its whole text. The syncer is not excluded:
a console `Reconciler error` that is neither a conflict nor a cancellation still counts. The two phrases are the
apiserver's fixed Conflict message and Go's `context.Canceled` text, which no other error carries, so testing them
against the whole line cannot hide a different error. No other rule extracts `err` to exclude it; the rest read JSON
keys of services that log JSON (`rest-dynamic-controller`, `snowplow`) and have no console-format source.
Tested in `tests/reconcile-error-dedup-docker.py`: a console conflict line does not match, a console non-conflict
`Reconciler error` does, and a JSON conflict line still does not.

## `sre-krateo-composition-reconcile-error` and failed definitions (0.1.64, by reconcileID in 0.1.79)

One failing CompositionDefinition used to open two incidents. core-provider requeues a definition it
refused for a failed Ready reason (ValuesSchemaMissing, Unavailable, ...) with error backoff by design,
so it logs `Reconciler error` about 1.4 times a minute for it, and `sre-krateo-definition-not-ready`
already fires on the same definition.

0.1.64 left those lines out by joining the definition to its latest Ready in the 5-minute definitions
pull. That had an entry gap: the alert could fire before the first pull showed the failure. Since
0.1.79 the exclusion is atomic. core-provider 2.13.146 logs one Info line per refused reconcile,
`definition refused`, with `reason`, `verdict` (`failed`), `namespace`, `name`, `generation` and the
`reconcileID` controller-runtime also puts on that reconcile's `Reconciler error` line (contract:
core-provider `docs/internals/engine-log-lines.md`). A reconcile-error line for the CompositionDefinition
controller (`controllerKind`) is left out when a `definition refused` line with verdict `failed` and the
same `reconcileID` exists (ServiceName `installer`) in the last 20 minutes, the alert's 15 plus 5 for the
refusal being logged just before the error. No pull is involved. The field paths follow the documented
contract and are confirmed against live lines: on the production-like cluster with core-provider 2.13.160, the 49 `definition refused` lines of 7 days all carried the keys `controller`, `generation`, `level`, `msg`, `name`, `namespace`, `reason`, `reconcileID` and `verdict` (plus trace fields), all with reason `Unavailable` and verdict `failed`; the 49 `reconcileID`s were distinct and each matched exactly one `Reconciler error` line.

The observe-only case is covered from 2.13.153. A definition that carries `krateo.io/management-policy`
observe-only and whose resource is absent gets provider-runtime's `CreateWithheldByPolicy` error, which
`Reconciler error` logs like any other. core-provider 2.13.153 logs a `definition refused` line for it too,
with `reason` `CreateWithheldByPolicy`, `verdict` `failed` and the same message and keys as every other
refusal (core-provider `docs/internals/engine-log-lines.md` at 2.13.153), so the same `reconcileID` join
leaves it out. Between 2.13.146 and 2.13.152 that reconcile had no refusal line and was counted; there is
no text match standing in for it any more. Nothing is left to a fallback: the one other failed-verdict
reason written by provider-runtime (`CreateWithheldByPolicy`, a create withheld by policy that is not
observe-only) returns no error, so it logs no `Reconciler error` line and has nothing to pair.

Still counted: any other controller's line (compositions, other providers), and a CompositionDefinition
error with no refusal line (a converging or transient error, or a refusal with another `reconcileID`).
A line with an empty `reconcileID` is never left out.

**Order.** The alert is right only where core-provider is 2.13.153 or later: against an older one no
refusal line exists (or none for the observe-only reason) and the duplicate returns. The chart declares
`krateo.io/requires-core-provider: ">= 2.13.153"`, which installer's `check-chart-requires-floors` holds at pin time, so this chart cannot be
pinned before core-provider. The message and key names are held to the contract at the tag in
`hack/core-provider-pin.yaml` (2.13.164) by `hack/check-cd-ready-reasons.py`; a renamed key, or a contract
that no longer says the observe-only error logs the refusal line, fails CI. Tested in
`tests/reconcile-error-dedup-docker.py`.

## `sre-rest-controller-vendor-5xx` (0.1.50)

A vendor's API answering 5xx to the generated REST controllers: the Deployments that run
`rest-dynamic-controller`, 34 on a production cluster (the GitHub provider's `github-provider-kog-*-controller`
among them). When a vendor fails, every resource of the affected kind fails its resync together, and
before 0.1.50 no alert caught it: the controllers log `Cannot observe external resource`, not
`Reconciler error`.

**What it counts.** Container log lines whose JSON `service` is `rest-dynamic-controller` (written by
the binary, so it holds whatever the Deployment is called; `ServiceName` is the Deployment), whose
`msg` is `Cannot observe external resource`, and whose `err` carries a 5xx status. The controller
formats a vendor status as `unexpected status: <code>: invalid status code: <code>`, so the filter is
`match(err, 'status( code)?: 5[0-9][0-9]')`. Each failure also logs a `Performing REST call` line,
which the `msg` filter leaves out so a failure counts once. 4xx is left out on purpose: 401, 403 and
404 mean credentials, permissions or a missing object, and each resource reports those on its own
status. In the 7 days to 2026-11-16 there were no 4xx observe failures on a production cluster at all.

**Not per kind.** Grouping is out on both sides. alert-provider's `groupBy` is for metric alerts
only: its CRD refuses it on a log alert (`!has(self.groupBy) || has(self.metricRef)`,
`helm/alert-provider-crds/templates/crd.alert.yaml`, the same rule live on a production cluster with
alert-provider 0.2.85). And the metric a `Metric` could group,
`rest_dynamic_controller.external.request.count` (with `http.response.status_code`), is off on
a production cluster: `rest-dynamic-controller` exports it only with `OTEL_ENABLED`, and none of the 34
controllers' ConfigMaps sets that key (0.1.51). So the alert counts all kinds together, and the kind
is named in two places instead:

- the Incident's records, which alert-provider groups by `ServiceName` and pod for a container log,
  so they name the failing controller (`github-provider-kog-pullrequest-controller`);
- the runbook's query, which returns kind, status, failures and distinct resources (for the outage
  below: `PullRequest`, `503`, 321, 17) and never selects `err`, which can carry the vendor's
  identifiers.

**Threshold and window: 20 rows in each of 2 consecutive 15-minute windows.** Measured on a production cluster,
every epoch-aligned 15-minute window from 2026-11-09 17:30 to 2026-11-16 19:00 (678 windows); only 9
were non-empty:

| window (UTC) | rows | what | state after it |
|---|---|---|---|
| 11-10 16:00 | 4 | 500, 3 Repositories | OK |
| 11-10 21:15 | 2 | 502, 2 PullRequests | OK |
| 11-11 15:00 | 1 | 503, 1 PullRequest | OK |
| 11-12 13:30 | 28 | 503, one failed resync of all 17 PullRequests (13:37) | PENDING |
| 11-12 13:45 to 14:15 | 0 | | OK |
| 11-12 14:30 | 102 | 503, 17 PullRequests | PENDING |
| 11-12 14:45 | 34 | 503, 17 | **ALERT** (at 15:00) |
| 11-12 15:00 | 88 | 503, 17 | ALERT |
| 11-12 15:15 | 68 | 503, 17; the last failure at 15:25:59 | ALERT |
| 11-12 15:30 | 0 | | OK (at 15:45, 19 minutes after the last failure) |
| 11-16 06:30 | 1 | 504, 1 Repository | OK |

2026-11-13, -14 and -15 had none, out of about 16,000 `rest-dynamic-controller` lines a day.

- The isolated failures are at most 4 rows, the outage's sustained windows at least 34.
- Two windows in a row keeps a single failed resync from firing: the 13:37 burst was every
  PullRequest failing once, then 57 minutes of successes. It goes PENDING, which notifies nothing.
  It also keeps the outage to one firing instead of two.
- **The floor (corrected in 0.1.51; 0.1.50 said "about 10 rows per resource").** A resource resyncs
  every 3 minutes (`REST_CONTROLLER_RESYNC_INTERVAL`, unset on all 34 controllers on a production cluster), so a
  window holds up to 5 failed passes per resource, fewer when the vendor fails intermittently. A
  failed pass logs 1 to 6 rows: the pass, then one per error retry (1 s base, doubling, at most 5)
  until a retry succeeds. On a production cluster that was 2 rows in the 11-12 outage (a retry about 1.4 s later
  failed too) and 6 rows in 31 s for one hard failure on 11-10. So one resource gives 5 to 30 rows
  a window, and 20 rows needs:

  | rows per failed pass | resources needed, every pass failing |
  |---|---|
  | 1 (the failure clears on its first retry) | at least 4 |
  | 2 (the 11-12 outage) | at least 2 |
  | 6 (hard down, every retry fails) | 1 |

  It needs more resources against an intermittent failure or a longer resync. At a 5-minute resync
  a window holds 3 passes, so it needs at least 7 resources at 1 row a pass.
  `sre-rest-controller-vendor-5xx-persistent` catches the 1-to-3-resource outage that this alert
  misses.
- A kind that resyncs less often than every 15 minutes leaves empty windows, and an empty window
  restarts the count, so this alert can't see a vendor outage on such a kind.

`tests/vendor-5xx-alert-docker.py` (workflow `check-vendor-5xx-alert`) renders both Alerts, checks their
specs, and replays these counts (`tests/fixtures/vendor-5xx-production.json`, counts only) as synthetic
rows through the rendered `where` in ClickHouse 26.10.3.7, with the 4xx, non-status, other-controller
and HyperDX-echo controls left out. Needs alert-provider 0.2.69 (`runbook`; `consecutiveWindows` on a
log alert since 0.2.64).

## `sre-rest-controller-vendor-5xx-persistent` (0.1.51)

This alert uses the same `where` as `sre-rest-controller-vendor-5xx`. It fires on **at least 4 rows in
each of 4 consecutive 15-minute windows**: a vendor 5xx that has persisted for an hour, however few
resources it hits. Diego asked for it on 2026-11-16, after the fast alert's floor turned out to be 4
resources, not 2.

- **Why 4 rows, not 5.** One resource has up to 5 failed passes a window. client-go jitters the
  resync, and an intermittent vendor fails only some passes. A threshold of 5 would let one window
  of 4 break the streak, in exactly the outage this alert is for.
- **Why 4 windows.** A failure has to last an hour. Every isolated failure on a production cluster sat in a single
  window. The 4 rows of 500 on 11-10 reach the threshold and go PENDING, which notifies nothing.

Replay on a production cluster's counts:

| case | fast (>= 20 x 2) | persistent (>= 4 x 4) |
|---|---|---|
| (a) 11-12 outage, 17 PullRequests, 503 | ALERT 15:00 to 15:45 | ALERT 15:30 to 15:45 (the 15:15 window is its 4th), the same outage |
| (b) isolated 500 x4, 502 x2, 503 x1, 504 x1 | OK | OK, the 500s PENDING for one window |
| (e) quiet day 11-15 | OK | OK |
| (c) one resource, 75 min, 1 or 2 rows a pass, 5 start phases | never | fires in every phase |
| (d) one resource, 45 min, 1 row a pass, 5 start phases | never | never |
| (f) one resource, 75 min, resync jittered +-20 s | never | fires |
| (g) one resource, 75 min, failing 4 of every 5 passes | never | fires (4 rows a window) |
| (h) a single 4-row window, then quiet | never | never |
| (i) one resource hard down (6 rows a pass), 45 min | fires | never (3 windows) |

**Limit.** With 2 or more rows a pass, as in the 11-12 outage, 2 failed passes reach 4 rows. A
45-minute failure that starts 7 minutes into a window touches 4 windows (6, 10, 10 and 4 rows), so it
fires. The test asserts this so the behaviour stays visible. The "an hour" in the description holds
at 1 row a pass. With more rows a pass, it's 45 to 60 minutes, depending on where the failure starts
relative to the window boundaries.

When both alerts fire, they open two incidents for one outage. The persistent alert's runbook says to
work the outage under the fast alert.

## `sre-krateo-definition-not-ready`, `-stuck-converging` and `-converging-too-long` (0.1.62)

A CompositionDefinition that cannot become Ready is not an error in core-provider: the reconcile
succeeds and writes `status.conditions[type=Ready]` False. No Kubernetes Event says so and none says
it cleared, so the source is the condition itself. otel-collector-deployment 0.3.25 reads every
definition every 5 minutes and writes one `otel_logs` row each, `telemetry.source = 'k8s-objects'`, the
object trimmed to `metadata.name`, `namespace`, `generation` and `status.observedGeneration`,
`conditions`. The event alerts select `k8s-events` and the log alerts `''`, so neither counts them;
`tests/definition-alerts-docker.py` runs every other default log Alert over 553 rows of definitions and
asserts 0. Roll the collector first: on an older one no row carries the tag and both alerts are silent.

**A paused definition pages nothing from these three alerts (0.1.93).** Annotation `krateo.io/paused` is deliberate, so the
three `where` clauses leave out a row whose conditions hold a pause witness, defined once in
`templates/default-alerts.yaml` (the token `%NOT_PAUSED%` in values). The witness is exactly two
triples of `status.conditions` (type, status, reason): `Synced`/`False`/`ReconcilePaused`, written by the provider-runtime
reconciler (pause annotation, since before v1.27.0) on every paused pass on every version, so it is the primary signal; a paused
definition's Ready can show any earlier value (`True`/`Available`, a failed reason, `Creating`); and, from core-provider 2.13.164
(provider-runtime v1.31.0), provider-runtime also writes `Ready`/`Unknown`/`ReconcilePaused`, only when a spec change is pending.
`ReconcileGracefullyPaused` is a composition reason and is not a witness. While paused, `observedGeneration` is
not stamped, so the stuck alert would see a lagging generation: its subquery leaves the paused rows out as well, so
right after an unpause the rows collected while paused do not fire it at once, and a definition needs 25 minutes or
more of unpaused, unobserved pulls. Known edge, not handled: after an unpause the converging-too-long alert reads
Ready's original `lastTransitionTime`, so a definition paused while `Creating` for longer than its bound can fire on
its first unpaused pull if it is still `Creating`. Run in `tests/definition-alerts-docker.py` (paused, 2.13.164
witness, negative control without the pause, and the unpause case).

**`sre-krateo-definition-not-ready`** (above 0, 15m: any row). The reason sets are (status, reason)
pairs, as core-provider's table gives them at 2.13.136: healthy `True`/{`Available`, `ScaledToZero`,
`UpdateWithheldByPolicy`}, converging `False`/{`Creating`, `Deleting`}, unevaluated
`Unknown`/`NotObserved`. The alert fires on a Ready whose status is not `True` and whose pair is not a
converging or unevaluated one: the six failed reasons (`Unavailable`, `RemoteChartUnreachable`,
`SchemaDefaultContradiction`, `ValuesSchemaMissing`, `DerivedNameTooLong`, `CreateWithheldByPolicy`,
all with clearance `indefinite`) and any `False` or `Unknown` pair the table does not list, so a reason
a later release adds fires. A `True` never fires, whatever its reason. The converging and unevaluated
pairs belong to `-converging-too-long`, below.

- **Threshold 1.** One pull is enough. By core-provider's table a normal rollout is not `Unavailable`:
  it writes that for a chart it cannot read, 0 replicas without scale-to-zero, a rollout that gave up
  at its `progressDeadlineSeconds`, availability lost after a completed rollout, or a pool member
  without its Lease. An `Unavailable` seen mid-roll would be core-provider misclassifying that state:
  report it to core-provider, do not raise the threshold. (An earlier version of this alert held for 2
  pulls on the unmeasured belief that a roll shows `Unavailable`; that belief is withdrawn.)
- **One series.** A log alert cannot be grouped (the CRD refuses `groupBy` without `metricRef`), so
  the incident is a count and the definition is in its rows. The runbook's first query lists them
  (namespace, definition, reason, never the message). It resolves when the rows stop arriving.
- **The runbooks** (all three) say: read the Ready reason and message on the live definition; take the
  action from core-provider's `docs/cd-ready-reasons.json` at the tag in `status.writtenBy.version`
  only when `status.writtenBy.name` is `core-provider`, and when that version is not a tag or
  `writtenBy` is absent, read the file at HEAD and say so; the owner is `status.chart.maintainers`
  (name and url), and when it is absent the owner is unknown and is not guessed.
- **CI.** `hack/core-provider-pin.yaml` pins the tag (the one place core-provider's version is named
  here). `hack/check-cd-ready-reasons.py` reads copies of the table and of the log-line contract at that tag
  (`tests/fixtures/core-provider-<tag>/`, held to the pin by sha256, so no pull request waits for a server) and fails unless the alert's list is
  exactly the table's converging and unevaluated Ready (status, reason) pairs, that every healthy row is
  `True` and no failed row is, and that the `where` keeps its `status != 'True'` clause; fail-closed on a
  tag without copies, a copy that is not the pinned one, fewer than 12 Ready rows (2026-11-28), an unknown verdict, or a pair both failed and not.
  `tests/check-cd-ready-reasons.py` shows it refusing an extra converging or unevaluated pair, a
  converging pair the table dropped, a healthy pair that is not `True`, a failed pair that is `True`,
  a reason under another status, an empty table and a pin moved without its copies, and passing an extra healthy
  `True` pair and an extra failed one. Both run on a change to any of them or to the chart's values.

**`sre-krateo-definition-stuck-converging`** (above 0, 15m). `metadata.generation` is the spec
core-provider was asked for and `status.observedGeneration` the last it finished; they differ briefly
after any change. A definition stuck there can stay Ready or sit in Creating, so no failed-reason rule
sees it. A count in one window cannot say "the same definition for 30 minutes" (a roll of many
definitions, each unequal for one pull, would look the same), so the `where` holds a subquery: a row
counts only when its definition has, in the last 35 minutes, at least 6 rows with the two unequal and
none with them equal. 6 of 7 pulls tolerates one missed; the 6 span 25 minutes, 30 when none was
missed. It reads `now()` in the subquery and needs the table written `otel_logs`. A row with no
`status.observedGeneration` is not assessable: it counts as neither unequal nor equal, so a definition
without one never fires, and one absent pull is tolerated like a missed one. That rule is right for
CompositionDefinitions, where core-provider stamps `status.observedGeneration`. A future convergence alert over
kinds generated by oasgen (rest-dynamic-controller resources) must NOT reuse it: from oasgen 1.x the
rest-dynamic-controller stamps `observedGeneration` only on converged objects and deliberately omits it on
refusal, drift, a pending update or a latched non-convergence. For those kinds an absent `observedGeneration`
is a signal, not a gap. Not exercised against a running HyperDX: the test runs the
rendered `where` in ClickHouse 26.10.3.7.

Run in `tests/definition-alerts-docker.py` (synthetic rows dated from now): ValuesSchemaMissing and
each of the six failed reasons fire at 3 pulls, at 2 and at 1; an unrecognised `False` or `Unknown` pair
fires, and so does a listed reason under another status; a `True` with an unrecognised reason does not;
the pairs Creating, Deleting, NotObserved and the three healthy ones do not; a failed Ready under `k8s-events`,
`''`, no source or another resource does not; unequal generations for 30 minutes fire, for 10 and 20
do not, one missed pull still fires, two do not, recovery at the latest pull does not. On a production cluster on
2026-11-28 all 79 definitions are Ready=True with equal generations: no row would count.

**`sre-krateo-definition-converging-too-long`** (above 0, 15m). A controller that never rolls out sits
at `Ready=False` `Creating` with `generation` equal to `observedGeneration`, and a deletion held by a
finalizer sits at `Deleting`: neither is a failed reason and neither moves a generation, so the two
alerts above are silent on them. This one fires on a Ready condition in a converging reason (or
`Unknown` `NotObserved`, clearance `next pass`) whose own `lastTransitionTime` is older than a bound.
The bounds are one map, `defaultAlerts.definitionConvergenceBounds` in values, by reason with the
condition's status, and the `where` is built from it (`withConvergenceBounds`), so changing one is a
values change and nothing else:

| reason | status | bound | why |
|---|---|---|---|
| `Creating` | False | 30 min | a backstop. Creating lasts until the CRD is Established and the controller Deployment has rolled out; core-provider writes `Unavailable` (a failed reason, caught by the not-Ready alert) when that Deployment misses its `progressDeadlineSeconds` (Kubernetes default 600 s). A definition still Creating after 30 minutes is one where that has not happened |
| `Deleting` | False | 120 min, **provisional** | derived, not measured: the definition waits for its compositions to delete, each up to a 15-minute helm wait plus the 5-minute child teardown grace (core-provider's `composition.go`). That teardowns run one after another is unverified, and the controller runs 10 workers, so they may overlap |
| `NotObserved` | Unknown | 15 min | clears on the next reconcile; 15 minutes is three pulls of the same condition |

No file in this repository bounds a definition's deletion (there is no helm uninstall hook timeout
here), so the 120 minutes of `Deleting` is **provisional**: derived from core-provider's figures above,
not measured. Move it with the values once a real deletion has been timed. The Creating bound is not
`COMPOSITION_CONTROLLER_HELM_TIMEOUT`, which bounds a composition controller's helm operations and does
not apply to a definition. `hack/check-cd-ready-reasons.py` fails when the table has a
converging reason, or one whose clearance is `next pass`, with no bound, a bound for a reason that is
neither, or a bound whose status is not the table's.

**Never both with the stuck alert.** This `where` leaves out a row whose `generation` differs from its
`observedGeneration`, and the stuck alert counts only such rows, so no row is in both. A definition in
`Creating` for hours that is then edited belongs to the stuck alert once its generation has lagged for 25
minutes; for the few pulls between, neither counts it. Run in `tests/definition-alerts-docker.py`:
`Creating` since 31 minutes fires and since 29 and 10 does not, `Deleting` since 121 fires and since
119 and 10 does not, `NotObserved` since 16 fires and since 14 and 5 does not; the wrong status for a
reason, a healthy or a failed reason, another source and an unparseable time do not; and `Creating`
for 40 minutes is this alert's with equal generations and the stuck alert's with a lagging one.

## `sre-krateo-definition-waiting-for-controller` (0.1.128)

A definition that uses scale to zero rests with no controller pod and starts one when a composition needs it.
From core-provider 2.13.193 a CompositionDefinition carries `status.scaleToZero.waitingSince` (RFC 3339, UTC,
whole seconds): since when compositions wait for a controller that has no available pod. core-provider removes
it when a pod is available, when the last composition is gone and when the definition no longer uses scale to
zero, and refreshes it every 15 seconds while something waits. When Ready says it too (`False`
`ControllerNotRunning`, or any other reason `sre-krateo-definition-not-ready` fires on) that alert fires and
this one does not. This alert is for the rest: the same wait under a Ready that does not say it.

It fires on the newest reading of a definition (the pull every 5 minutes; the newest row in the last 15 minutes)
when that row is at most 11 minutes old, its `waitingSince` is more than 10 minutes before the row's own time,
and its Ready is not one the not-ready alert fires on. The same text of that term is in both wheres, and the
test asserts it, so a definition is never in both. Off, by design: a `waitingSince` that is missing,
unreadable (not whole-second UTC RFC 3339) or later than the row; a definition deleted since or a pull that
stopped (the newest row is older than 11 minutes, so it does not fire for ever); a paused definition. One
definition waiting fires it whatever the others do.

**Timing.** The wait must be older than 10 minutes in a reading, and readings are 5 minutes apart, so the
earliest the alert can open is about 10 to 15 minutes after the wait began, plus up to one evaluation interval
(15 minutes). **Needs otel-collector-deployment 0.3.38**, which keeps `status.scaleToZero` in the trimmed row;
before it the key is missing and the alert is silent. **Known overlap:** `Ready=False` `Creating` is not a failure
to the not-ready alert, so a definition that waits and stays in `Creating` past its bound is also the
converging-too-long alert's. High, like the not-ready alert (the compositions cannot be created or updated); a
maintenance window suppresses it (a controller cannot start while its node or cluster is being worked on). Not
marked as recovered by OK, because OK also comes when the pulls stop. `tests/definition-alerts-docker.py` runs
each half of the condition against its control.

## `sre-rbac-denied-burst` and `sre-upstream-timeouts` read snowplow's `err` object (0.1.73)

Both are extended-tier rules over container text. Snowplow no longer logs an apiserver Status's text: its
failure lines carry the key `err`, an OBJECT `{status, reason, msg_sha256, service_accounts}` for a
Status, and a scrubbed STRING for its own faults (dial, parse, context, page-budget timeout, refused
destination). A refused request therefore no longer contains `is forbidden: user`, and a Status 504 or 429
contains no timeout text, so the text match alone stopped seeing snowplow's.

Each `where` gains one arm, ORed with the existing text match:

| Alert | Added arm |
|---|---|
| `sre-rbac-denied-burst` | `ServiceName = 'snowplow' AND JSONType(Body, 'err') = 'Object' AND JSONExtractInt(Body, 'err', 'status') = 403` |
| `sre-upstream-timeouts` | the same guard with `JSONExtractInt(Body, 'err', 'status') IN (504, 429)` |

The text match stays: it still counts other services, and snowplow's own faults, which are strings
(`"err":"context deadline exceeded"` matches the timeouts' text arm). A Status with another status (200,
404, 401, 500), a line of another service with the same object, and a line with the object under an old
key (`error`) match neither arm. `ServiceName` for a container line is the Deployment, `snowplow`, as for
`sre-incident-checks-unknown` and `incident-provider`.

These arms need snowplow 1.12.88 or later, whose log lines carry `err` this way; the chart declares the floor as the annotation
`krateo.io/requires-snowplow: ">= 1.12.88"`, next to `krateo.io/requires-alert-provider: ">= 0.2.90"`. Before that release they
match nothing and the alerts behave as in 0.1.72. Run in `tests/definition-alerts-docker.py` (case g), over
snowplow's own sample line and the same group with other statuses.

## `sre-rbac-denied-burst` counts denied users (0.1.75)

Measured on a production cluster over 7 days, the snowplow arm of `sre-rbac-denied-burst` (status 403) matched 407 lines and
**0 came from a real user's request**. Snowplow stamps `work_origin` at each driver's root, a closed set: `unknown`,
`customer`, `background`, `prewarm-path`, `refresher`, `cohort-seed`, `prewarm-engine-boot`, `prewarm-reseed` (added with
snowplow 1.12.91) and one more stale-replace origin. Only `customer` is a user's request; the rest is snowplow's own warm-up, refresh and background work. The
snowplow arm now requires `JSONExtractString(Body, 'work_origin') = 'customer'`; the threshold (above 20 in 15m),
interval, tier and signal are unchanged, and the displayName and description say it counts denied users. The text arms
for other services are unchanged.

A background 403 is snowplow's per-identity re-check denying an identity that legitimately lacks access: by design,
and steady state. That holds with or without `sa_dial` on the line. `sa_dial` records the endpoint the call went
through (the background drivers always dial through snowplow's service-account endpoint), not who refused, and snowplow's
service account has cluster-wide read, so it is not a signal of a missing grant. Nothing in this chart keys on `sa_dial`
or on log level (repeats are logged at DEBUG). Snowplow 1.12.91 adds that field, `err.deny_by`, and 0.1.76 builds the
"own credential refused" alert on it (next section).

The Alert is extended tier, so the default render is identical to 0.1.74's. `sre-upstream-timeouts` (status 504 or
429) is unchanged: it never read the origin, and a gateway timeout or throttle from any origin is a real upstream
problem. Run in `tests/definition-alerts-docker.py` (case i) over real line shapes: customer 403s count in the rbac rule
whatever `sa_dial` says; refresher, cohort-seed and the other background origins count in no rule with `sa_dial` absent,
false or true; other statuses count in neither; and a control shows the 0.1.74 where counted the background rows.

## `sre-rbac-denied-burst` and the wording `403 Forbidden` (0.1.130, 0.1.139)

A denial is recognised as `is forbidden: User ...` and as `403 Forbidden[, <kind>]`, in three shapes:

- with `failed: ` in front, `<step> failed: 403 Forbidden`, anywhere in the line;
- bare, as the beginning of the line's own `err` or `error` (or of a part of it after `; `), followed by nothing, a comma or a semicolon;
- with other words in front (0.1.139), `<step>: 403 Forbidden`, in the line's own `err` or `error`, followed by the same.

A sentence such as `403 Forbidden by the gateway` does not count, nor do the words `HTTP error: 403 Forbidden`; a web request that is refused in other words (`failed to fetch URL : 403 Forbidden`) counts. Another refusal in the same text still counts.

**One refusal, one count.** A controller built on provider-runtime writes two lines for one refused pass: its own (`Cannot observe external resource`, with the
key `request`) and controller-runtime's `Reconciler error`, which repeats the text with the step in front (`observe failed: 403 Forbidden, secrets`). The second is
counted and the first is left out, by its `msg` and the key `request`, for the messages whose pass returns the error (after a failed create, a refused write of the annotations is not counted: that pass returns the create's error). A line with no second one
(`Cannot disconnect from provider`, or a controller that writes no `Reconciler error`) counts by itself. The older wording is counted per line, as before. Limits: a pass
whose status write fails as well returns that error instead, so its denial is not counted in that pass; words directly in front without a colon
(`the answer was 403 Forbidden`) are not recognised. `tests/error-text-forms-docker.py` runs each pair, the controls and the counter-tests.

## `sre-snowplow-credential-refused` (0.1.76)

Snowplow 1.12.91 writes `err.deny_by` inside the structured `err` object of every line that carries a 401 or 403 `err`.
Two values exist:

| `err.deny_by` | meaning | alert-worthy |
|---|---|---|
| `snowplow` | snowplow's own per-identity re-check denied an identity that legitimately lacks access: by design | never |
| `apiserver` | the Kubernetes API refused the call | yes, on background work |

`work_origin` is a closed set (`unknown`, `customer`, `background`, `prewarm-path`, `refresher`, `cohort-seed`,
`prewarm-engine-boot`, `prewarm-reseed` and one more stale-replace origin) and only `customer` is a user's request; a
user's denied request is `sre-rbac-denied-burst`'s. So an `apiserver` refusal on any other origin means snowplow's OWN
credential was refused on background work: a missing RBAC grant, or a stale service-account token. The owner is snowplow.

From 0.1.120 the alert says what is certain: an upstream (the API server or another service) refused snowplow with 401 or 403, not that
snowplow's own credential certainly was. The display name changed with it ("An upstream refused Snowplow (401 or 403)"); the Alert's name
stays, so nothing is recreated. Two changes to the where:

- The message `prewarm.engine.seed.expected_deny` is left out. A later snowplow release writes `err` as a group there, 401 or 403 with
  `deny_by` `apiserver`, and that refusal is normal.
- The message `prewarm.seed_loopback_token_unavailable` counts when `err` is TEXT that begins `authn returned 401: ` or `authn returned 403: `
  (`work_origin` `unknown`): the authentication service refused snowplow's service account. The beginning of the text is matched exactly on
  purpose: if snowplow rewords it, the alert goes quiet and the test that holds the old beginning fails in review, instead of the change
  passing unseen. The runbook names the message and the first 20 characters of that text.

| Alert | where | threshold |
|---|---|---|
| `sre-snowplow-credential-refused` (extended, `containerLogs`) | `ServiceName = 'snowplow' AND ((JSONType(Body, 'err') = 'Object' AND JSONExtractInt(Body, 'err', 'status') IN (401, 403) AND JSONExtractString(Body, 'err', 'deny_by') = 'apiserver' AND JSONExtractString(Body, 'msg') != 'prewarm.engine.seed.expected_deny') OR (JSONExtractString(Body, 'msg') = 'prewarm.seed_loopback_token_unavailable' AND (startsWith(JSONExtractString(Body, 'err'), 'authn returned 401: ') OR startsWith(JSONExtractString(Body, 'err'), 'authn returned 403: ')))) AND JSONExtractString(Body, 'work_origin') != 'customer'` | above 1 in 15m (any occurrence; above is >=, and 0 was refused by alert-provider as true for every window, until 0.1.115) |

The runbook groups by `work_origin`, `err.status` and the line's `restaction_namespace`, `restaction_name` and `path`. It
prints no error text: the lines carry only `msg_sha256`. A line without `deny_by` (snowplow before 1.12.91) is not
counted, so on an older snowplow the rule silently counts 0; the chart declares `krateo.io/requires-snowplow: ">= 1.12.91"`
and the reason text `krateo.io/requires-snowplow-reason` that installer's floors gate prints when a pin violates it.
`krateo.io/requires-alert-provider-reason` does the same for the alert-provider floor. Each reason sits in the same change as
its floor. Run in `tests/definition-alerts-docker.py` (case j) over real line shapes: `apiserver` 403 and 401 from
`refresher`, `cohort-seed` and `prewarm-reseed` count; `deny_by` `snowplow`, a missing `deny_by`, `customer` with
`apiserver` (which counts in the rbac rule instead; both are asserted) and other statuses do not.

## `sre-krateo-composition-reconcile-error` is split in two (0.1.74)

The rule was named and described as "composition reconcile errors". Measured over 7 days, its log arm
(controller-runtime "Reconciler error" lines) matched only core-provider's CompositionDefinition controller (210 rows),
external-secrets (8) and git-provider (5): the composition dynamic controllers never write that literal (it is not in
unstructured-runtime at any version in use). Its second arm, the `CannotObserveExternalResource` reason, was meant to
cover the composition side, but the clause also requires `telemetry.source = ''` (container logs), and all 930
`CannotObserveExternalResource` rows in 7 days on a production cluster carry `k8s-events`: **that arm never matched**.

- `sre-krateo-composition-reconcile-error` keeps the "Reconciler error" arm and every exclusion unchanged; the
  `CannotObserveExternalResource` arm is removed, and the displayName is "Krateo — controller reconcile errors"
  (the CompositionDefinition controller and other controller-runtime operators), with no claim about compositions.
  Its behaviour does not change, since the removed arm matched nothing.
- `sre-krateo-composition-observe-failure` (core, new): `telemetry.source = 'k8s-events'`, type not `DELETED`, reason
  `CannotObserveExternalResource`; more than 3 rows in 15m (the dead arm's numbers). It counts event rows, so it opens
  incidents. Event alerts are not gated by `containerLogs` (that flag gates only rules with `signal: containerLogs`, the
  filelog-source rules), so it renders on every install. It is one series: alert-provider refuses `groupBy` on a log
  alert (CRD rule `!has(self.groupBy) || has(self.metricRef)`), so the stuck resource is named by the runbook's query,
  which groups the event rows by the involved object's kind, namespace and name and prints no event message.

Tested in `tests/definition-alerts-docker.py` (case h): events above the threshold count in the new rule and in no
reconcile-error row; the same under `telemetry.source = ''`, type `DELETED` or another reason do not count; the
"Reconciler error" arm counts exactly as before; and the 0.1.73 where counted no `k8s-events` row.

Separately, the SLO prerequisites no longer say snowplow and the frontend stamp `krateo.sli.error`: the collector computes it (comment and docs only, nothing rendered changes).

## `sre-krateo-composition-refused` (0.1.130)

core-provider's composition controller writes the Info line `composition refused` once per pass that fails because the chart cannot be rendered with the composition's
values. Its keys are `kind`, `apiVersion`, `namespace`, `name`, `reason`, `generation` and `traceId`; it carries no message. The alert (High, core, container logs) reads
the exact `msg` and the `reason`, and nothing else of the text. **The line exists from core-provider 2.13.197 on. Before 2.13.197 the alert stays silent, and its silence does
not mean that no composition was refused.**

**Which reasons.** `TemplateRefused`, `ValuesSchemaViolation` and `InspectorRejected`: they stay until a person changes the values, the chart or the versions. Not `InspectorUnavailable`
(chart-inspector gives no answer; the observe-failure alert and the alerts on its pod speak for it) and not `UnservedKind` (it passes when the CRD arrives). A reason that is added later is
silent until it is added to the alert.

**When it fires.** A composition (kind, namespace and name) counts when its lines within 15 minutes span at least 5 minutes. One refusal alone writes several lines within half a minute, the quick
retries, so a number of lines would fire on one passing fault. After those a pass comes every 60 seconds with core-provider's chart, every 3 minutes with the program's own default: 5 minutes are
about five refused passes in a row, or three. That is longer than a rollout of chart-inspector or a value that is corrected at once. A resync interval of more than 15 minutes would leave
no two lines in one window, and the alert would not fire. Two separate refusals of one composition that lie 5 to 15 minutes apart count as one.

**When it ends.** 15 minutes after the last line. HyperDX looks once per 15 minutes, so the alert opens 5 to 20 minutes after the first line and ends at the first look 15 minutes or more after
the last. **OK is not proof of recovery:** a controller that is asleep or stopped writes no line, and neither does a composition that was deleted. The alert is therefore not marked as recovered by OK, and it
fires again when the composition is refused again.

**One series.** A log alert cannot be grouped, so one alert stands for all compositions and the runbook's query lists every one with its newest reason. The query fills `trace_id` only when the line's
`traceId` has 32 hex characters; without tracing it is a short id that leads nowhere.

**One fault, one alert.** The controller also records the event `CannotObserveExternalResource` for a refused composition that exists already. `sre-krateo-composition-observe-failure` leaves out the events
of a composition with a refusal line of these reasons in the last 20 minutes (same kind, namespace and name). In the first 5 minutes of a refusal neither alert fires. The events are left
out only while this alert renders: when it is switched off (`defaultAlerts.disabled`), when `defaultAlerts.containerLogs` is false, or when an own `defaultAlerts.alerts` list does not have it, a refused composition's
events count in the observe-failure alert. An own copy under another name does not leave them out. A maintenance window holds the alert back.

`tests/composition-refused-alert-docker.py` runs each reason, the short refusals, the clock of a refusal of 40 minutes, both alerts over the same rows, the runbook's query, and a counter-test for each term.
`tests/default-alerts-customise.py` renders the observe-failure alert with this one on and off in each of these ways, with a counter-test.

## A provider that cannot connect, and an object that cannot be observed (0.1.137)

A Krateo controller does two things at every try that fails: it writes an error line, and it records a Kubernetes event. An event whose text stays the same is written again only about every 30 minutes, so a
count of events says little about how long a fault lasts, and nothing when the text never changes. `sre-krateo-provider-connection-failure` and `sre-krateo-composition-observe-failure` therefore read the
error lines, `msg` exactly `Cannot connect to provider` and `Cannot observe external resource`, where container logs are collected.

**When it fires.** Per object (kind or controller, namespace, name, and the namespace of the pod that wrote the line): the newest line is at most 15 minutes old, another one lies 5 to 15 minutes before it, and the
lines of the 15 minutes before the newest lie in at least 3 different minutes. A short fault with its quick retries does not fire. HyperDX looks once per 15 minutes, so the alert opens 5 to 20 minutes after
the first line for a controller that tries about once a minute, later for a slower one.

**Limits.** A controller that tries again less often than about every 7 minutes is not seen reliably, and one that waits 15 minutes or more is not seen at all. The rule does not look at tries in between that worked: three
failures in different minutes, the first and the last at least 5 minutes apart, are enough. Conflicts (`the object has been modified`, 409) and canceled requests do not count, in the same forms as in
`sre-krateo-composition-reconcile-error`: they go away with the next try. An object that fails with nothing but conflicts for a long time is therefore not reported by these alerts.

**When it ends.** About 15 minutes after the last line: the object works again or was deleted, but also when the controller is stopped or asleep, or when its lines do not arrive. **OK is not proof of recovery**, so neither alert is
marked as recovered by OK.

**Where container logs are not collected** (`defaultAlerts.containerLogs` false) the same two alerts read the events `CannotConnectToProvider` (2 in 15 minutes) and `CannotObserveExternalResource` (3). They can go back to OK while the fault lasts, and
their descriptions say so.

**One fault, one alert.** controller-runtime writes a second line, `Reconciler error`, for the same failed try, and its error begins with `connect failed:`. `sre-krateo-composition-reconcile-error` leaves out that line and no other line of the pod, but only for a pod that wrote
`Cannot connect to provider` in the last 20 minutes, and only while the connection alert reads the lines. So a connection that fails for less than 5 minutes opens neither. A refused composition stays with `sre-krateo-composition-refused`. A
CompositionDefinition whose chart cannot be read is also reported by `sre-krateo-definition-not-ready`, with the reason, and a vendor API that answers with 5xx also by `sre-rest-controller-vendor-5xx`.
Core-provider and the providers that connect to a system also write `Reconciler error` when an object cannot be observed, so for their objects `sre-krateo-composition-reconcile-error` can open beside
`sre-krateo-composition-observe-failure`; a composition's own controller writes only the one line.

**`sre-pod-oomkilled`** also counts the kubelet's event `SystemOOM`: the node ran out of memory and stopped a process that belongs to no container. Kubernetes writes no event when a container passes its own limit; one that keeps doing so
is reported by `sre-pod-crashloop`.

**A single stop at a container's own limit.** From 0.1.139 on it is reported when Kubernetes gives OOMKilled as the reason. `sre-pod-oomkilled` also reads the metric `k8s.container.restarts`. It fires when the restarts of a container rose in the last 30 minutes and the reason of its last end
(`k8s.container.status.last_terminated_reason`) is `OOMKilled`. The reason stays on the metric for as long as the container runs, so the rise is needed as well; both are read per pod uid, because a StatefulSet's new pod has the
old one's name. The alert holds for about 30 minutes after the stop. While it does, the rows shown with it are any log rows, not the cause: query 2 of the runbook names the container.
A container that keeps passing its limit is also reported by `sre-pod-crashloop`.

- **It needs otel-collector-deployment 0.3.41 or later.** With an older one no reason is stored, only the events count, and the silence says nothing about containers.
- **Not seen:** a process that is stopped while its container goes on, a container that is not started again (a Job's pod: `sre-job-failed`), and a stop before the first reading of a new pod, whose restarts then never rise.
- The patterns of `defaultAlerts.foreignWorkloads` leave out the containers of the pods they match, as they do for events.

`tests/container-memory-limit-docker.py` runs the condition over made-up readings, with a counter-test for each term.

`tests/error-line-alerts-docker.py` runs the conditions over the lines and events that real controllers wrote in an hour (`tests/fixtures/controller-error-lines.jsonl`), over slower rhythms and short faults, with a counter-test for each term.

## `sre-krateo-composition-release-lost` and `sre-krateo-composition-objects-shared` (0.1.136)

Both read what core-provider's composition controllers report about Helm releases. They match reasons, types, the component and attribute values, never a text.

**`sre-krateo-composition-release-lost`** (Medium). A composition is deleted when its Helm release is already gone. The controller then deletes the objects recorded in the composition's status and writes the event
`ReleaseLost` on the CompositionDefinition, with the composition as the related object. The alert counts the event only with type `Warning`: objects are left that do not carry the release's marks, that could not be read or
deleted, that did not finish in time, or that stay because it is not known whether the composition was replaced. A `Normal` one does not count: everything was deleted, is kept as the chart asks, belongs to a successor, or could not be looked at again after an earlier pass had finished with it. The alert goes
back to `OK` about 15 minutes after the last event, and the incident holds the state until a person closes it. It is not a gate that looks back a day: while an alert is red alert-provider hands it on at every poll, and
a gate matches ordinary log rows, so the incident would be compared with rows of any workload, and one that was closed would be followed by a second one for the same event. The Alert carries
`observability.krateo.io/analysis: human`: the open incident takes every further event without a comparison, also one of another composition, and the runbook's query lists all of them. It sets `Ignore` for maintenance
windows, because the event can come a single time. It does not see a composition whose CompositionDefinition cannot be read: the controller then writes only to its log. The
counter `composition_teardown_without_release_objects_total` is not used, because a series that starts with its first count shows no rise.

**`sre-krateo-composition-objects-shared`** (Medium). An object of a composition's chart also belongs to another Helm release that exists: each overwrites the other, and deleting either deletes the object for both. The event
`ObjectsShared` comes only when the list changes, so the alert reads the gauge `composition_shared_objects`, which stays above 0 as long as the state does. Only `owner` `exists` counts: `gone` puts nobody in danger, and
`unknown` and `unread` are look-ups that failed. One series per controller (`service.instance.id`, its Deployment); two 15-minute windows in a row, because an object that moves between two releases is in both for a moment. The
controllers send the metric only with `otel.enabled` in core-provider's chart. It is a notification and opens no incident (it does not set `opensIncident`). It goes back to `OK` when the reading is 0 and also when the series ends (a controller that stopped), so OK is not proof.

**Without the event or the metric both stay `OK`.** `tests/composition-release-alerts-docker.py` runs both conditions and both runbook queries over rows that must fire and rows that must not, with a counter-test for each term.

## `sre-snowplow-register-filling` and `sre-snowplow-register-full` (0.1.136)

**These two are for snowplow up to 1.12.103.** What each one reads there and from 1.12.104 on (0.1.141):

| | snowplow up to 1.12.103 | snowplow 1.12.104 and later |
|---|---|---|
| the register | a fixed limit, 1,000,000 dependencies unless `env.DEPS_MAX_RECORDS` is set | no limit of its own: it counts in the memory of the stored answers (`RESOLVED_CACHE_MAX_BYTES`) |
| when it is full | a dependency is not recorded, and a page part may show old data | whole answers are evicted, with their dependencies, and built again when somebody asks |
| `max_records` | the limit | 0, or `env.DEPS_MAX_RECORDS` where it is set: a second limit at which answers are evicted |
| `-filling` | as below | never fires: pods that report `register_records` in `snowplow_resolved_cache` are left out, because a register near a limit is ordinary there |
| `-full` | as below | cannot fire: `dropped_cap` is always 0 |
| a full store | no line | `sre-snowplow-memory-full` (below) |

`env.DEPS_MAX_RECORDS` can be removed when snowplow is updated to 1.12.104. The rest of this section is about snowplow up to 1.12.103.

snowplow keeps a register of which stored page part depends on which object, up to a limit (`env.DEPS_MAX_RECORDS` in snowplow's values). A dependency that finds no room is not recorded: the page part is then renewed only
when its time runs out, and may show old data until then. snowplow reports the register as the gauge `snowplow_deps`, by the attribute `stat`: `records` (held now), `max_records` (the limit) and `dropped_cap` (dependencies
that found no room, counted since the process started).

- **`-filling`** (Medium): `records / max_records` of one pod was above 0.8 in every reading of the last 15 minutes, with at least 12 minutes read. A short peak does not fire it. A limit of 0 or no limit: no alert.
- **`-full`** (High): the newest `dropped_cap` of a pod that reported in the last 15 minutes is above 0. The count does not go down, so the alert stays on until snowplow restarts.

Both are log alerts with a gate, the shape of `sre-collector-queue-filling`. A metric alert's `ratio` adds all pods together and cannot be grouped, so an empty pod would hide a full one.
They read per namespace and pod, and take the limit from the metric. Both are on while the register is full: an `OK` of the early one would read as a recovery.

**After a restart with a higher limit** the old pods' readings stop and the new pods start with an empty register. HyperDX looks once per 15 minutes, on the clock. `-filling` needs 12 minutes with a reading, so it is
off at the first look after the old pod has been silent for about 4 minutes: within 20 minutes. `-full` lets go of the old pod 15 minutes after its last reading: within about 30 minutes. When the process
restarts inside the same pod, both are off at the first look, because its newest readings are low. If the new limit is too low as well, they fire again.

Limits: `OK` also comes when a pod stops reporting, so neither is closed by the program, and both carry `observability.krateo.io/analysis: human`. An incident of `-full` that is closed before the restart is followed by a
new one. `-filling` needs a reading about once a minute, which is the default; with a longer `OTEL_METRIC_EXPORT_INTERVAL` it stays silent. Neither can fire while no log row arrives in the window. A maintenance window holds
both back, and a state that is still there fires afterwards.

**Without the metric both stay `OK`.** `tests/snowplow-register-alerts-docker.py` runs both conditions and the runbook's query over rows that must fire and rows that must not, the restart minute by minute, and a counter-test
for each term.

## `sre-snowplow-object-not-refreshed` and `sre-snowplow-api-server-unreachable` (0.1.136)

snowplow answers from copies of the objects it shows. It keeps them current with subscriptions to the API server, and compares each kind with the API server from time to time.

**`sre-snowplow-object-not-refreshed`** (High). snowplow reports an object it could not refresh by itself: the comparison found a difference, and the copy of this kind cannot be read anew while the process runs. It writes the
line `cache.store.repair_unsupported` with the kind (`gvr`) and the number of objects (`keys`), and adds 1 to the counter `snowplow_store_verification` (`stat` `store_repair_unsupported_total`). The alert reads the line: it comes
with every count, names the kind, which the counter does not, and needs no comparison across a restart. Every line counts. The line comes again at the next check of that kind, an hour later by default, so the alert is `OK` in
between, and the incident holds the state until a person closes it (`observability.krateo.io/analysis: human`). The runbook lists the kinds, shows with the gauge `snowplow_store_factory_divergence_age_seconds` whether the
difference is still there, and names what helps: a restart of all snowplow pods. It sets `Ignore` for maintenance windows, because the line can come a single time.

**`sre-snowplow-api-server-unreachable`** (Medium). A snowplow pod got no usable answer from the Kubernetes API server for about 10 minutes. The pod stays Ready and answers from its copies, so no alert about pods sees it, and `sre-upstream-timeouts` (extended) can at most count the first lines, not the state. It is a log alert
with a gate on two counters of `snowplow_informer_watch`: `confirm_retained_unknown_total` (questions about a kind without a usable answer, asked every 30 seconds) and `watch_errors_total` (broken or failed subscriptions). A minute
counts when both together rose by at least a quarter of the kinds the pod follows (`snowplow_informer_servable`, `state` `registered`), and 10 such minutes of the last 16 fire it. One API group that is down stays far below, and a
restart of the API server is over sooner. HyperDX looks every 5 minutes, so an outage of 10 minutes is not missed between two looks. The rise is taken from reading to reading within one pod and one process start, so a restart of snowplow is no rise.

The two limits, a quarter of the kinds and 10 of 16 minutes, are chosen, not measured in operation.

Limits: when packets are dropped without an answer, snowplow waits for each timeout, so the counters rise more slowly and the alert can come later. It needs a reading about once a minute, which is the default. It does not see a
pod that never became Ready (`sre-container-not-ready`) or that sends no metrics. `OK` is not proof for either alert. Neither can fire while no log row arrives.

**Without the line or the metrics both stay `OK`.** `tests/snowplow-refresh-alerts-docker.py` runs both conditions and the runbooks' queries over rows that must fire and rows that must not, a restart of the pod among them, and a
counter-test for each term.

## `sre-snowplow-memory-full` and `sre-snowplow-watch-quiet` (0.1.141)

Both need snowplow 1.12.104 or later and are silent up to 1.12.103.

**`sre-snowplow-memory-full`** (Medium). Stored answers and the register of their dependencies share one budget. When it is used up, snowplow evicts the answers that were not used for the longest time. At each check of the
store (every 5 minutes by default, `RESOLVED_CACHE_SUMMARY_EVERY_SECONDS`) it writes one line `cache.memory.full` while that lasts, with the settings whose limit was reached (`limits`) and what went since the last check.
Answers stay correct. A full store by itself is ordinary for a cache, so the alert asks for two things in one pod, over 45 minutes: at least 3 such lines, and at least 10 answers that somebody missed. These are the sum of
`evicted_watched` (an open page was showing it), `not_stored` (it found no room) and the rise of `snowplow_customer_serves_cold_total` with the `cause` `evicted_memory` (a request waited while it was built again; people and machines
count). One answer can count more than once. The runbook names the settings to raise, and the pod's memory limit with them. The incident is closed when these numbers together stay below 10 for an hour, not when the line stops.

10 is an absolute number. On a platform with very many requests, callers who come back after a long absence can reach it while almost every answer is served from the store. The counter holds only the answers that had to be built,
so it gives no share of all answers; the runbook's second query shows both numbers side by side.

**`sre-snowplow-watch-quiet`** (Medium). `watch_quiet` of the gauge `snowplow_informer_servable` is the number of kinds whose subscription has given nothing for more than 75 seconds, not even the sign that the API server sends
about once a minute. snowplow cannot tell then whether its copies are current, and marks the answers made from them as stale. **It is harmless while it is short**: the API server restarts, a connection is
opened again, and snowplow catches up by itself. A kind on which nothing changes is not counted while its subscription is open, because the periodic sign still comes; a kind that never sends one counts only when it has no open subscription. The alert fires when it lasts: above 0 in every reading of 15 minutes, with at least 12
minutes read. The state is a number, so two kinds that take turns fire it too. The runbook finds the kind and the reason in snowplow's lines `cache.watch.quiet` and `cache.watch.broken`.

It does not matter how many kinds are silent. Many of them can be silent without an error, for example when the subscriptions open and stay empty, and `sre-snowplow-api-server-unreachable` counts errors only. So a pod is left out
only while the gate of that alert holds for it: an outage of the API server opens one incident, and a silence that goes on after it, or that never had an error, opens this one. When the counters of that alert rise slowly (packets
dropped without an answer), both can fire. Whoever switches that alert off or changes its condition loses the outages it would report: this one still leaves them out.

After a restart of snowplow a kind counts as quiet only when its first list is complete. A kind whose first list fails is therefore not in `watch_quiet`, and the alert goes to `OK` without a repair. It is not in the condition, because
snowplow asks the API server for such a kind and answers nothing old, and because a kind it may not read, or that no longer exists, stays in the same state for good. The runbook's first query shows these kinds as `not_read`
(`registered` minus `synced`), and the incident is closed only when they are explained.

The limits (3 lines, 10 answers, 45 and 15 minutes) are chosen, not measured in operation.

Limits: with `RESOLVED_CACHE_SUMMARY_EVERY_SECONDS` above about 20 minutes, `-memory-full` sees too few lines and stays silent. With `LOG_LEVEL` `error`
snowplow does not write that line at all (the default `warn` does). `-watch-quiet` needs a reading about once a minute, which is the default. `OK` is not proof for either alert: it also comes when the pod is gone.
Neither can fire while no log row arrives. A snowplow of another platform whose lines or readings reach this store raises them too; the namespace in the first query says whose it is.

`tests/snowplow-register-alerts-docker.py` and `tests/snowplow-refresh-alerts-docker.py` run the conditions and the runbooks' queries over rows of both versions of snowplow, with a counter-test for each term.

## The session relay alerts (0.1.105)

Four core metric alerts, and a fifth behind a switch (below), over what the session relay pushes by OTLP (scope `krateo.llm.relay`, cumulative,
every 60 s). Each has a Metric CR (`relay-metering-dropped`, `relay-creditstate-missing`,
`relay-creditstate-corrupt-entries`, `relay-creditstate-unhealthy`) and a 15-minute interval, except `unhealthy` (below).

| Alert | Metric (table) | Aggregation | Fires when |
|---|---|---|---|
| `sre-session-relay-metering-dropped` | `relay.metering.dropped` (sum, `otel_metrics_sum`) | `increase` | the counter rose by 1 or more in the window: billing records failed to export or were dropped, so session time is unbilled |
| `sre-session-relay-creditstate-missing` | `relay.creditstate.missing` (gauge, `otel_metrics_gauge`) | `max` | the last reading of a 15-minute window is 1: the credit-state ConfigMap vanished after it was read, so suspensions cannot be enforced |
| `sre-session-relay-creditstate-corrupt` | `relay.creditstate.corrupt_entries` (gauge) | `max` | the last reading of a 15-minute window is 1 or more: an owner whose entry is corrupt cannot be suspended |
| `sre-session-relay-creditstate-unhealthy` | `relay.creditstate.unhealthy` (gauge) | `min`, per pod, 5m, two windows in a row | the last reading of a pod is 1 in each of two 5-minute windows (about 10 minutes): that pod refuses new sessions (`creditstate_unhealthy`) |

**`unhealthy` is a sustained, per-pod reading (0.1.122).** The relay sets `relay.creditstate.unhealthy` to 1 from process start
until its first successful credit-state read (seconds), then to 0 or 1 by health, so a maximum over 15 minutes would
fire on every restart and rollout. HyperDX reads a gauge as each series' last reading in an interval, so the earlier
text "the minimum over 5 minutes" was not what ran (a startup 1 that was the last reading of a window fired). The
alert takes the last reading of each of two 5-minute windows in a row (`consecutiveWindows: 2`), one series per pod
(`groupBy` `k8s.pod.name`, which the node agent's k8sattributes puts on the resource when the relay exports through it),
and fires when a pod's reading is 1 in both: the relay reports every 60 s, so a startup 1 of seconds is followed by a 0
in the same window and stays quiet, one healthy replica cannot mask an unhealthy one, and the runbook says a few
seconds of 1 at startup is expected. If the relay's points carry no pod name the group is one series and a healthy
replica masks. `relay.creditstate.missing` and
`corrupt_entries` start at 0 and become non-zero only on a real condition, so they keep one 15-minute window.

**Which service.** The alerts' `labels` select the relay's points by the resource attribute `service.name`, written
once as `defaultAlerts.sessionRelay.serviceName` (default `krateo-llm-relay`); the four alerts carry the token
`%SESSION_RELAY_SERVICE%`, which `templates/default-alerts.yaml` replaces, so an install whose relay exports under
another name changes one value. A metric alert's labels hold one value per key, so this is one name and not a list.
The scope name cannot be selected by a label either; the relay's metric names (`relay.*`) are its own, so another
service is not mistaken for it, and `service.name` keeps a second relay deployment under another name out.

**Counter increase and resets.** `increase` is passed to HyperDX unchanged (alert-provider `MetricSelect`), which
computes it in `renderChartConfig.ts` (the Sum branch, HyperDX 2.46.0): per series (`cityHash64(ScopeAttributes,
ResourceAttributes, Attributes)`, so a restart of the same pod is the same series and a new pod is a new one), the
Rate of each point is `greatest(Value - previous point, 0)`, and the increase is the sum of Rate over the window. The
source query reaches back one window, so a drop between the last point before the window and the first inside it is
counted. A reset (a lower value) is clamped to 0, never counted as its own value, so a relay restart neither fires nor
hides drops that come after its first point. `groupBy` is not offered with `increase`, so the value compared is the
sum over the replicas. The counter is exported every 60 s, so a drop shows within about one export interval.

**Known blind spot.** Drops recorded before a counter series' first exported point after a (re)start are not seen: that
point has no predecessor (a new series, as after a pod replacement) or sits below the old value (a reset, clamped to
0), so its own value is not counted. The relay exports `dropped = 0` at start, so a series begins at 0 and every later
drop is an increase; the case "first point 0, then a rise" fires, and "restart straight to a value above 0" and "a new
pod whose first point is above 0" do not. `tests/session-relay-alerts-docker.py` holds all three.

**No data.** The four metric alerts are `above` with threshold 1 (`above` is `>=`): a window with no points reads 0,
which is below 1, so an install that has no relay, or a relay that is down, does not fire any of them. Silence is the
fifth alert's.

**`sre-session-relay-silent`, behind `defaultAlerts.sessionRelay.enabled` (default false).** The relay writes one OTel
log record when a process starts and then every 60 s: resource `service.name` the relay's (the same value as above),
scope `krateo.llm.relay`, one attribute `event.name = relay.heartbeat`, an empty body. The alert counts those rows in
`otel_logs` over 15 minutes and fires `below 1`, the shape of `sre-alert-provider-stalled`; one count across all
replicas (no `groupBy`), so a rollout that replaces pods does not fire it, and one replica of several going quiet does
not either. A metric alert has no absence, which is why this one reads logs. The `where` is `ServiceName = <service>
AND ScopeName = 'krateo.llm.relay' AND LogAttributes['event.name'] = 'relay.heartbeat'`, so the relay's other rows
(billing records) and another service's heartbeats do not count. **Gate:** an empty window IS the signal here, so
with the switch off (the default) the alert is not rendered at all, and an install without a relay cannot fire it.
The installer turns it on with the relay's first roll. The gate is for this alert only; an entry opts in with
`gate: sessionRelay` (values schema), and the other four relay alerts are always shipped. With the switch on the
default render has one Alert more.

`tests/session-relay-alerts-docker.py` renders the Alerts and runs each rendered spec on ClickHouse over recorded
fixture rows: a firing case, a quiet case, no data, a counter reset with no false fire and a real increase after it,
the blind spot, and a decoy from another service name, which none of them counts; for the silence alert, heartbeats
from one and two replicas, a pod replacement, a stop of 15 minutes, no rows at all, a decoy service and rows without
`event.name`, and that it is not rendered with the switch off.

From 0.1.142 the five metric alerts open incidents ([Metric alerts that open an incident](#metric-alerts-that-open-an-incident-01142)).

The alerts are Alert and Metric CRs only; no ClickHouse CR change.

## The collectors' own loss alerts

`sre-collector-audit-records-lost` (Critical) and `sre-collector-losing-data` (High) read the loss counters the collectors write about themselves (`config.selfTelemetry`, one definition for the daemonset, deployment, gateway and tailsampling charts). The counters are cumulative since the collector started, so "max at or above 1" alone would stay red until that collector restarted and hide the next loss. They are LOG alerts with a look-back gate, the shape of the gateway config alerts: the `where` is one scalar subquery over `otel_metrics_sum`, true while some series ROSE, and the alert counts the window's log rows while it holds. A series is all the attributes of a row (the pod and the other resource attributes, reason, exporter, receiver, the signal and transport the collector writes, from otel-collector-daemonset 0.1.65) plus the counter's start time, so a restart is a new series and each signal and each transport is a series of its own; it rose when its largest value in the last 24 hours is larger than its largest value before that (0 when it did not exist), looking back 48 hours. So the alert is red for 24 hours after the last loss and then off; a second loss turns it red again; a loss during a ClickHouse outage shows once the store is back, because the counter still holds it. Being log alerts they open an Incident. The rows HyperDX shows with the alert are not the cause: the first sentence of the description says so and the runbook holds the query that names the pod, reason, exporter and receiver, how many were lost and between which two readings; for audit records that is what belongs in the audit documents. `tests/collector-loss-window-docker.py` runs the `where` from values.yaml against rows of known ages in ClickHouse, and reports the rows the query reads.

Without container logs (`defaultAlerts.containerLogs` false) the two, and `sre-collector-queue-filling`, render too from 0.1.139 on, with the same condition and severity. The alerts read the collector's own counters, as last stored by a running collector. That needs otel-collector-daemonset 0.1.60 or later with `config.selfTelemetry` on; from 0.1.64 on the queues in front of the store are sized in bytes and refuse when full, which is what the queue alert was written for. The runbook of `sre-collector-audit-records-lost` then names `sre-audit-queue-not-sent`, because `sre-audit-export-failing` does not render without container logs. An entry's `fromContainerLogs` must set `where` or `evidenceWhere`; without either the chart does not render. `tests/collector-alerts-without-logs-docker.py` runs them that way.

Limits, stated and tested:
- A log alert counts log rows, so it cannot fire while no log row arrives in its window (log collection down). Without container logs those rows are events and what programs send over OTLP. It reads `otel_metrics_sum` with an unqualified name, which the `hyperdx` user may select.
- A loss right before a collector restarts during a ClickHouse outage is in no counter: the counter lives in the collector's memory and a collector cannot start while ClickHouse is away (its exporters create their tables at start). Records dropped in that window are visible only in the senders' own counts (their recordsLost / recordsDropped log lines) and logs. The sealed audit table cannot show them: it seals only what arrived, so an intact chain says nothing about completeness.
- `otel-collector-deployment` ships with `selfTelemetry.enabled: false`: its default image (ghcr.io/krateo-platformops/otel-collector up to 1.0.11, core v0.118.0) compiles in no otlp receiver, and the render fails when it is turned on with that image. **As long as that collector (the events collector) runs on that image its own losses are only on its port 8888: no alert and no table of this chart reads them.**
- `otel-collector-export` has no ClickHouse and writes only to outside destinations, so its own statistics stay on its port 8888 and are not collected by this.
- While ClickHouse is away nothing is written, so the alerts are blind then and read the loss after recovery.

## `sre-maintenance-window-open-too-long` (0.1.121)

A planned `MaintenanceWindow` that nobody closes holds back the incidents of every alert that does not set `maintenancePolicy: Ignore`. This alert (Medium, `Ignore`, 1h)
fires when a window started more than `defaultAlerts.maintenanceWindows.openMaxHours` hours ago (24 by default, at least 1) and has no end, or an end still ahead. Its
`where` only gates on a subquery of `krateo_maintenance_windows` (the table the maintenance sync fills every 5 minutes, which `hyperdx` can read) and on container-log
rows being present, so it is rendered only with `defaultAlerts.containerLogs` and the new gate `maintenanceSync` (ClickHouse, the schema applier and `maintenanceSync` on).
The runbook query lists the windows; how to close one is in [maintenance-windows.md](maintenance-windows.md#a-window-nobody-closed).

## `sre-audit-page-table-behind`, `sre-audit-page-table-doubled`, `sre-audit-page-check-stopped` (0.1.129)

Three alerts (High, `Ignore`) for the table behind the portal's Audit page ([audit-page-table.md](audit-page-table.md)), rendered with the gate `auditPage`
(`auditPage.enabled`, the schema applier and ClickHouse on) and `defaultAlerts.containerLogs`. Each `where` only gates on a subquery of `page_check_3` (up to 0.1.144 `page_check`, in 0.1.145 `page_check_2`), the small table the
second refreshable view fills (`hyperdx` may read it), and on container-log rows being present. `-behind`: a day differed between `krateo_audit` and the table in each of the
newest ten checks, from 23:00 on without the oldest of the nine days (the refresh is stopped or failing, and the page is stale while it reads the table; or the table holds more rows). `-doubled`: a day holds more rows in the table than in the source in the
last five minutes (rows may have been copied twice; nothing heals this by itself, and the runbook asks for the comparison before anything is rebuilt). `-check-stopped`: the newest check is older than five minutes, or there is none and the table is older than `auditPage.firstFillMinutes` (60 by default; an empty `page_check_3` is quiet until then, because the schema applier starts the check after the first fill). While `page_check_3` does not exist yet, during an update, the question ends with an error and HyperDX leaves the alert's state as it is ([audit-page-table.md](audit-page-table.md#alerts)). The audit log itself is
never touched; the runbooks give the queries and the way back: the page reads `krateo_audit` itself ([why not `auditPage.read: source`](audit-page-table.md#the-way-back-piece-by-piece)).

## `sre-security-reads-not-recorded` and `sre-security-reads-expiry-too-short` (0.1.144)

Two alerts for the record of who read the table for security logs ([security-log-table.md](security-log-table.md#who-read-the-table)), rendered only with `global.securityLogReads.enabled`. Both read
`default.security_reads_check`, the small table that the view `krateo_security.rv_security_reads_check` fills every five minutes; `hyperdx` may read it. It holds times and the expiry, no statement.

**Not recorded** (High, `Ignore`, 5m). It fires when one of these is so:

1. For 60 minutes there was no good copy, or no new line in ClickHouse's own log or in the check table. After the switch-on, and after a start of ClickHouse, it waits until a copy can have run.
2. The record differs from the server's log for a statement of the last three hours (`missing`).
3. ClickHouse counted a failed write of one of its own logs (`flush_errors` rose), and a check of the last hour saw it. Write the time into the incident, and look at the disk first. An hour later the alert is quiet; a person closes the incident.

Nobody reading the security logs does not set it off. A view that is not there is made again by the schema CronJob within 15 minutes, normally before this alert. If HyperDX shows an error at this alert, look whether the check table is there; the CronJob
makes it again as well.

**What to keep on beside it.** The rows both alerts count come from `otel_logs`, so keep `sre-clickhouse-disk-headroom`, which covers the disk, and the alerts of the collectors on. See [Scope of the record](security-log-table.md#scope-of-the-record).

- **See it:** `SELECT checked_at, copied_at, log_at, missing, flush_errors FROM default.security_reads_check ORDER BY checked_at DESC LIMIT 24`, for example as `exec_reader`. `copied_at` stands still: the copy. `log_at` stands still: the server's log.
  `checked_at` stands still: the check. `missing` above 0: `SELECT EventTime, User, Kind, Statement FROM krateo_security.v_security_read_log WHERE EventDay >= today() - 1 AND Kind NOT IN ('Select', '') ORDER BY EventTime DESC LIMIT 50` as `default` shows the changes of the views and of the record.
- **Repair it** as `default`, which sees the views: `SELECT view, status, last_success_time, exception FROM system.view_refreshes WHERE database = 'krateo_security'`. A view that is `Disabled` is started with
  `SYSTEM START VIEW`; code 497 is a missing right; a missing view comes back with the CronJob `krateo-observability-clickhouse-schema`, whose log says why when it does not. A view that differs from the chart's: drop it. The one the CronJob makes
  copies the last six hours again.
- **Copy what is behind.** The next good copy takes the last six hours by itself. Up to three days are copied by hand, so do it within that time: [Copying a longer time by hand](security-log-table.md#copying-a-longer-time-by-hand).

**Expiry too short** (Medium, `Ignore`, 15m). The table of the record deletes its rows earlier than class A of the security logs is kept, or its expiry has another form than the chart gives it. Raise it by hand:
[Another expiry](security-log-table.md#another-expiry). The schema Job writes its WARN line about the same table as before.

## `sre-llm-usage-not-accepted` and `sre-llm-usage-record-refused` (0.1.131)

krateo-llm-usage-writer 0.4.0 writes three fixed lines ([llm-usage-writer.md](llm-usage-writer.md#requests-and-refused-records)). Both alerts read the exact `msg` and `component` and nothing else of the text.
**Without that version they are silent.**

**Not accepted.** A pass has two parts, the current windows and one older block of 2 hours, and writes `usage accepted` or `usage not accepted` for each. The alert fires when the failures after
the last accepted line span at least 30 minutes. They are compared per namespace and per part: a pod lives for one pass, so its name is no key. Each pass looks at another older block, and a good
one must not hide a bad one, so an older line counts for all older blocks together and for its own block (`window_start`). When every block fails the alert opens after 30 minutes, when one block
keeps failing at its second turn, about 85 minutes after the first. A pass with nothing to send writes none of the lines and ends nothing. The alert ends with an accepted line, or when fewer than 30 minutes
of failures are left in the last 3 hours, which is why OK is not proof.

**What it does not report.** While ClickHouse is away the writer says so (`reason` `clickhouse`), but the line reaches `otel_logs` only when ClickHouse is back, and until then no alert is evaluated. The next pass
then usually succeeds before HyperDX looks, so this alert is not a report of a ClickHouse outage. A writer that is never started writes nothing.

**A refused record.** The line comes again on each turn of the record's window, for up to 32 hours, so the alert asks only whether there is one in 24 hours and says "at least one record". It names no owner.
A pass in which nothing at all was accepted blames no record: that is the first alert. While the record's window is one of the newest (about 30 minutes) the pass ends with exit code 3 and its Job fails, so
`sre-job-failed` can open beside this alert: both come from the same record.

**Catching up is off.** When showback does not let the writer read its sums, the writer sends only the newest windows and says so in a warn line (`catch-up is off: ...`). No alert reads that line.

`tests/llm-usage-alerts-docker.py` runs both over lines as the writer writes them, the clock of a disturbance, both runbook queries, and a counter-test for each term.

## `sre-job-failed` (0.1.130)

It counts Kubernetes events with the reason `BackoffLimitExceeded`, `JobFailed` or `FailedCreate`, and `DeadlineExceeded` when the event's object
(`involvedObject.kind`) is a `Job`. The Job controller writes `DeadlineExceeded` on a Job that ran past `activeDeadlineSeconds`. The kubelet writes the
same reason on a Pod with a deadline of its own, and that one does not count. `PodFailurePolicy` (0.1.136) counts on a `Job` too: the Job controller writes
it when a rule with the action `FailJob` in the Job's `podFailurePolicy` matches, for instance on an exit code, and the Job ends without another try. `FailedCreate` counts on every
controller that cannot create its pods, for instance because the ServiceAccount is missing.

All events are counted together, with no group: one or more in 15 minutes fires the one alert. Several events of one Job open one incident, and
another Job that fails while the alert fires joins the same incident. An alert on log rows cannot be grouped (a rule of the Alert CRD), so the incident
does not name the Job: the first step of the runbook is a query that lists kind, namespace, name, reason, first and last time and number of events.
It returns no message text, since a message can quote values, and it leaves out what `defaultAlerts.foreignWorkloads` leaves out of the alert
(when that does not fit in the runbook's 3,072 characters, the query goes without it and the runbook says so). A Job whose deadline is its normal end would fire at every run: give such a program
its own time limit, below the Job's deadline. `tests/job-failed-alert-docker.py` holds the rows that count and those that do not.

## Kyverno's queue: `sre-kyverno-requests-dropped` and `sre-kyverno-queue-long` (0.1.147)

For each object that a policy generates or changes, Kyverno keeps an update request until the work is done. Both alerts are about the number of these requests, in the one namespace
`defaultAlerts.kyverno.namespace` (`kyverno`).

**Requests are dropped** (High, on). One line with "the number of updaterequests exceeds the threshold" from Kyverno's admission or background controller is enough; the fields behind the sentence are not read. It means that Kyverno takes no further request for now, so
objects can be missing. The alert looks back 24 hours, so a line that is stored late counts too, and one line holds it for a day. What to do: do not restart Kyverno, stop what makes the requests, let the queue get empty, then compare the objects of these policies with what should exist. OK means only that no new
line came for a day. The alert ignores a maintenance window.

**The queue is long** (Medium, on, silent without its metric). It reads the gauge `kyverno_updaterequest_total`, which otel-collector-daemonset 0.1.79 stores with `config.kyvernoQueue.enabled`
([configuration.md](configuration.md)). It fires when every reading of 15 minutes is at least `defaultAlerts.kyverno.queueAtLeast` (100) and at least 12 of the 15 minutes have one. Every copy of the
controller reports the same number, so the lowest reading counts and nothing is added up; one lower reading keeps it quiet. It is a log alert with a gate because HyperDX takes only the last
reading of a gauge in an interval. **The limit is a starting value:** 100 for 15 minutes was not measured with every set of policies. Policies that make one request for each object can put hundreds into the queue for
less than a minute, so the duration matters, not a short peak. Look at a week of your own readings (the query in the runbook) and set `queueAtLeast` anew. What to do: see whether the number goes down, and which policy makes the requests. **Limit:** without readings it is silent, also when the controller stands still or cannot be
read. It is silent as well when Kyverno does not offer the number: that needs Kyverno 1.19 or later and its background controller's metrics as its chart has them by default (Prometheus, port 8000, no TLS). After turning the scrape on, run the runbook's query once: it must return rows. The alerts on pods report a controller that is down. A point that only marks the end of a series (bit 1 of `Flags`, stored with the value 0, for example when the controller's pod is replaced) is no reading.

`tests/kyverno-and-tenant-alerts-docker.py` runs both alerts and the three below, also over lines with colour codes, tabs and JSON as the programs write them, stored by the chart's own collector pipeline. The lines of Kyverno, `rolling back release` and `post failed; retried next poll` follow real ones; the two lines about a window that is given up follow the program's source and were not seen in a running one. `tests/kyverno-queue-scrape-docker.py` the scrape.

## `sre-control-plane-rollback-repeated` (0.1.147)

Off by default: `defaultAlerts.gates.controlPlaneRollback`. The control plane of a virtual cluster (container `syncer`) writes "rolling back release" when an update of something it installs is refused and
taken back. More than 3 such lines in 10 minutes in one namespace fire the alert (Medium): the update is tried again and again and does not arrive, while what ran before keeps running. Each namespace is counted by
itself. An alert on log lines has one state for all namespaces, so a second one joins the same incident. The query in the runbook gives the namespace, the number of lines and their times,
and no text of a line. The reason is only in the control plane's own log, which can quote values: read it there and copy nothing. The line has level `INFO`; the alert does not read the level. A pod that the virtual cluster copied to this cluster does not count, whatever its container is called. **Limit:** a control plane that is stopped writes nothing.

## `sre-usage-not-written` (0.1.147)

Off by default: `defaultAlerts.gates.usageNotWritten`. cmp-usage-collector's `child-reader` writes `post failed; retried next poll` with level `ERROR` when it could not write a tenant's usage. At least 10 such
lines for the same `tenant` in 30 minutes fire the alert (High); the program reads once a minute and writes one for each failed write. Level, `logger` and message are compared whole. Each tenant is counted by itself; lines without the field count together as one. The
query in the runbook names the tenant; neither it nor the alert shows the text of a line. What to do: all tenants at once point to the service the collector writes to, a single one to that tenant; each poll tries again, and the usage since the first line is to be compared
before the incident is closed. **Limit:** when the program is gone there is no line, and the alert is silent; the alerts on pods report that.

## `sre-usage-window-lost` (0.1.147)

Off by default, behind the same switch: `defaultAlerts.gates.usageNotWritten`. The same program writes `showback refused the window; not retried` or `window dropped after the late limit` when it gives a window of a tenant's
usage up. One such line in the last 24 hours fires the alert (High), because nothing tries again; one that is stored late counts too. `logger` and message are compared whole, the level is not read. The query in the runbook names the tenant and which of the two
lines it was, never the text of a line. What to do: stop the cause, then find out which period is missing in that tenant's usage. The alert ignores a maintenance window. OK means only that no new line came.
