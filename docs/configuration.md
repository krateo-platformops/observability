---
type: Configuration
title: clickstack-chart — configuration
description: The whole per-chart values surface — the ClickStack passthrough, the /events handler and retention TTLs, the collector pipelines, the single-replica sse-proxy — and the operational gotchas.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [configuration, values, clickhouse, opentelemetry]
timestamp: 2026-08-07T00:00:00Z
---

# Configuration

The per-chart `values.yaml` surface and the real operational gotchas. Everything is traced to
the charts; where a stale comment disagrees with the rendered chart, the chart wins. Every
chart ships a `values.schema.json` typing its full surface (that schema is also what
`core-provider` turns into the composition CRD — [api](./api.md)).

## The operator wrappers — the `operator:` passthrough

Both `charts/clickhouse-operator` and `charts/mongodb-operator` share one contract, enforced
by `values.schema.json` (`additionalProperties: false` at the root): exactly **two**
top-level keys.

| Key | Purpose |
|---|---|
| `global` | Helm global values propagated to the upstream subchart. |
| `operator` | The whole upstream chart's values, passed through verbatim (the Helm **alias** of the upstream dependency — see [overview](./overview.md)). |

The schema types only the keys the wrappers set; everything else the upstream chart documents
passes through unchanged (`additionalProperties: true` under `operator`).

### `charts/clickhouse-operator`

Wrapper defaults (`values.yaml`, chart 0.1.8):

```yaml
operator:
  webhook:
    enabled: false
  certManager:
    enabled: false
  rbac:
    namespaced: true
  controller:
    watchNamespaces: [krateo-system]
  metrics:
    enabled: false
  manager:
    resources:
      limits: {cpu: 500m, memory: 256Mi}
      requests: {cpu: 10m, memory: 128Mi}
    args: [--leader-elect, --disable-version-update-checks, --zap-log-level=info]
```

Everything else is the upstream `clickhouse-operator-helm 0.0.7` default. The upstream keys
that matter (all under `operator.`):

| Key | Upstream default | Effect |
|---|---|---|
| `controller.watchNamespaces` | `[]` (all) | Namespaces watched for `ClickHouseCluster`/`KeeperCluster`; the operator has its rights in them (next section). |
| `crd.enabled` | `true` | Ship the two CRDs with the release (templated). |
| `crd.keep` | `true` | `helm.sh/resource-policy: keep` on the CRDs — uninstall leaves them. |
| `manager.image.repository` / `tag` | `ghcr.io/clickhouse/clickhouse-operator` / `v` + appVersion (`v0.0.7`) | The operator image. |
| `manager.resources` | 10m/64Mi req, 500m/128Mi lim | Operator pod resources. |
| `manager.args` | `[--leader-elect]` | The operator's arguments; a list of your own replaces the whole list, so keep `--leader-elect`. |
| `metrics.enabled` / `port` / `secure` | `true` / `8080` / `true` | The operator's own `/metrics` page and its Service. |
| `rbac.namespaced` | `false` | `true` = a Role in each namespace of the list; `false` = ClusterRole (all namespaces). |
| `rbac.helpers.enabled` | `false` | Upstream's admin/editor/viewer roles for people; not rendered. |

#### The namespaces of the operator

The operator has its rights in the namespaces it watches: the one of the release, `krateo-system`, by default. `rbac.namespaced` and
`controller.watchNamespaces` are one setting in two values, and the chart does not render one without the other.

| Where ClickHouse and Keeper are | Values under `operator.` |
|---|---|
| `krateo-system`, and the release too | none |
| another namespace, and the release too | `controller.watchNamespaces: [databases]` |
| several namespaces | `controller.watchNamespaces: [krateo-system, databases, reports]`: the release namespace and every other one. Each has to exist before the update. The chart puts the same Role and RoleBinding in each. |
| any namespace, also ones made later | `rbac.namespaced: false` and `controller.watchNamespaces: []`: a ClusterRole |

Before an update to 0.1.8 list the namespaces that are in use. One that is not in the list keeps its running pods, and the operator does not
carry out changes there:

```sh
kubectl get clickhouseclusters,keeperclusters -A
```

- The update restarts the operator pod once. The ClickHouse and Keeper pods, their StatefulSets and their data stay as they are.
- `helm upgrade --reuse-values` keeps the values of the earlier chart, so nothing changes for the rights. Use `--reset-then-reuse-values`.
- After the update none of the release's own ClusterRoles and bindings is left. This command finds nothing:

  ```sh
  kubectl get clusterroles,clusterrolebindings -o json | jq -r --arg release clickhouse-operator --arg namespace krateo-system '.items[]
    | select(.metadata.annotations["meta.helm.sh/release-name"] == $release and .metadata.annotations["meta.helm.sh/release-namespace"] == $namespace)
    | .kind + "/" + .metadata.name'
  ```

  Helm reports a delete that fails only in its debug log, so look once after the update, with the name and the namespace of your release, and delete by hand
  what it finds. Roles of the controller that installs the chart don't have these annotations, and stay. With `metrics.enabled: true` the ClusterRoles
  `…-metrics-auth-role` and `…-metrics-reader` and the binding `…-metrics-auth-rolebinding` belong to the release.
- The way back is the earlier chart version, with no values.

The operator's own metrics page is off, since nothing in this stack reads it. With `metrics.enabled: true` it is served on port 8080 over HTTPS,
and the operator asks the API server who the reader is (TokenReview and SubjectAccessReview). These two have no namespace, so upstream renders a
ClusterRole for them, `…-metrics-auth-role`, and a ClusterRole for a reader, `…-metrics-reader`. With `metrics.secure: false` the page is plain HTTP for
every reader, and neither is rendered.

`tests/clickhouse-operator-rights-render.py`, `tests/clickhouse-operator-rights-kind.py`.

### `charts/mongodb-operator`

Wrapper defaults: **none** — `values.yaml` is an empty passthrough (`operator: {}`). Upstream
`community-operator 0.13.0` defaults are correct for the platform: the operator and the
`community-operator-crds` subchart install, and no sample `MongoDBCommunity` CR is created.
The upstream keys that matter (all under `operator.`):

| Key | Upstream default | Effect |
|---|---|---|
| `operator.watchNamespace` | unset (own namespace) | `"*"` = watch all namespaces (also widens RBAC). |
| `operator.operatorImageName` / `operator.version` | `mongodb-kubernetes-operator` / `0.13.0` | The operator image (from `registry.operator`, `quay.io/mongodb`). |
| `operator.resources` | 500m/200Mi req, 1100m/1Gi lim | Operator pod resources. |
| `community-operator-crds.enabled` | `true` | Ship the `MongoDBCommunity` CRD with the release. |
| `createResource` | `false` | `true` would create a sample `MongoDBCommunity` CR — keep `false`. |
| `agent` / `versionUpgradeHook` / `readinessProbe` | pinned versions | Sidecar images the operator injects into database pods. |

## `charts/krateo-observability` — the wrapper surface

The heavy upstream values live under `clickstack:` and are passed through verbatim; Helm's
top-level `global` propagates into clickstack and all its subcharts
(clickhouse / otel / hyperdx / mongodb).

### Global / exposure

- `global.storageClassName` is gone (0.1.65). clickstack stopped reading it in 2.0 (a render of
  0.1.64 held no `standard-rwo` anywhere) and 3.6.0 refuses a render that sets it. A volume's
  class is set in its claim spec: `clickstack.mongodb.spec`, `clickstack.clickhouse.keeper.spec`,
  `clickstack.clickhouse.cluster.spec`.
- **HyperDX UI exposure:** `hyperdxLoadBalancer.enabled: true`, `name:
  krateo-clickstack-app-lb`, `port: 3000`. Renders an ADDITIONAL `LoadBalancer` Service
  (upstream only emits the ClusterIP `krateo-clickstack`, ports 3000/4320); selector mirrors
  the upstream app pods, no hardcoded `loadBalancerIP`. Expose HyperDX through the installer
  CR / this flag, not by hand-patching the upstream Service.
- **HyperDX API exposure (in-cluster):** the `krateo-clickstack-api` ClusterIP Service
  (always rendered, `templates/hyperdx-api-service.yaml`) reaches the HyperDX Express
  backend directly at port 8000 — required for the Bearer-authenticated `/api/v2/*` external
  API, which 404s through the port-3000 Next.js proxy (it strips the `/api` prefix).
- `clickstack.hyperdx.ingress.enabled: false`; `clickstack.fullnameOverride:
  krateo-clickstack` (keeps ClickHouse/Keeper/Mongo names stable under `core-provider`'s
  random release names — every collector/sse-proxy ClickHouse reference hardcodes
  `krateo-clickstack-clickhouse-clickhouse-headless`).

### Krateo additions (this chart's own values)

- `defaultAlerts.extraAlerts` (array, default `[]`, 0.1.98) and `defaultAlerts.disabled` (array of unique
  strings, default `[]`): add alerts to the default set and drop default alerts by name, without replacing the
  list. `defaultAlerts.alerts` itself replaces the whole curated list when set. An extra's name that is a
  default's or is repeated, and a disabled name that matches no default, fail the render. See
  [Customising the alert set](./alerts.md#customising-the-alert-set-0198).
- `otelCredentials` → the `otel-clickhouse-credentials` Secret: `secretName`,
  `username: otelcollector`, `password` (empty since `0.1.112`: generated, 32 characters, kept on upgrade; a value
  set here is used as it is, and a published default is refused). It is the ClickHouse `otelcollector` user's own
  Secret (keys `username`, `password`, `password_sha256_hex`): the server reads that user's password from the key
  `password` through an environment variable, so the two cannot differ, and the Secret is rendered whenever the chart is
  (`otelCredentials.enabled` no longer switches it off). Created in the release namespace (the collectors' namespace),
  so no cross-namespace replication. The collectors read it into their environment: after a rotation they must be restarted.
- **Disk-full operator** (`0.1.59`): ClickHouse user `chops`, for
  [clickhouse-disk-full.md](clickhouse-disk-full.md). Its password is in Secret `clickhouse-chops-credentials`
  (`username`, `password`), generated once and kept. Do not set `users.chops.password_sha256_hex` in
  componentValues: the render fails on an inline hash for any chart user.
- **No published passwords** (`0.1.112`). Upstream clickstack's defaults (`otelcollectorpass` for `otelcollector`, `hyperdx` for
  `app` and for MongoDB's) were public, and `app` and `otelcollector` still carried them. Now: (1) both users read a generated
  password from the pod's environment (`{"@from_env": ...}`), Secrets `clickhouse-app-credentials` and
  `otel-clickhouse-credentials`, and the ClickHouseCluster object holds neither. Their upstream `password` key cannot be removed by a
  values file (a `null` in a chart's own values.yaml is dropped under Helm 4 before the subchart's defaults merge in), and ClickHouse refuses
  two kinds of password on one user, so the key is kept and made a reference; the variable carries the PLAIN password (every other user's
  carries a hash). (2) `clickstack.hyperdx.secrets.CLICKHOUSE_PASSWORD` and `CLICKHOUSE_APP_PASSWORD` are empty: nothing reads them
  (HyperDX gets its connection from Secret `hyperdx-clickhouse-connections`, the bundled collector is disabled, the check-alerts CronJob is
  refused). `HYPERDX_API_KEY` is `not-a-secret-enables-own-telemetry` (0.1.123; upstream's placeholder was a row of x's in the shape of a key, which
  scanners report): it is the value HyperDX's own telemetry SENDS in an OTLP header, no server in this stack checks it, and it opens nothing. It must NOT be empty:
  HyperDX starts its own traces and metrics only when it is not empty (`api/build/telemetry.js`, `decideSelfTelemetry`). It stays letters and dashes, a valid
  header value. `tests/no-published-passwords.py` holds that it is not empty, not upstream's value and not in the shape of a key. (3) HyperDX's default connection is that Secret (`DEFAULT_CONNECTIONS` from a Secret, `defaultConnections`
  empty, because upstream renders it with the password into the pod spec). HyperDX creates connections only for a team that has none, so an
  install that predates `0.1.112` stored `app`'s published password in MongoDB: the HyperDX pod's init container `wait-for-clickhouse-connection`
  waits until ClickHouse accepts the generated password, then rewrites every stored connection that logs in as `app` to this ClickHouse service
  (counts only, never a value), and runs on every start. (4) A password already stored in a chart-made Secret that hashes to a published default
  (a hash list in `templates/_published-passwords.tpl`, checked against the vendored chart by `tests/no-published-passwords.py`) is REPLACED
  by a generated one in the upgrade; any other is kept. (5) `global.clickhouseDefaultUser.closed` is `true` (below).
  `tests/no-published-passwords.py` renders every chart with its defaults and fails on any published credential (kind, name, key printed,
  never a value).
  **Upgrading an install from before `0.1.112`:** ClickHouse restarts once (two new variables on the pod, the users config changes), and the
  collectors' password changes in the same upgrade, so (a) before upgrading, check that nothing still connects as `default` from the network
  (`SELECT address, count() FROM system.query_log WHERE user = 'default' AND type = 'QueryStart' AND event_time > now() - INTERVAL 3 DAY GROUP BY address`: anything but `::1` and `::ffff:127.0.0.1` is a network client, and stops
  working; the chart keeps three days of `query_log`), and (b) right after the upgrade restart every collector workload (`kubectl rollout restart` of the node agent DaemonSet, the
  deployment collector and the tail sampler): they read the Secret at start. Until they do, ClickHouse refuses them (516) and they retry;
  the exporters keep 300 s of data in memory (`retry_on_failure.max_elapsed_time`, no persistent queue), so restarting them while ClickHouse
  is still restarting loses nothing that fits in that window, and older data is dropped. The way back for `default` is
  `--set global.clickhouseDefaultUser.closed=false` (a users.d reload, no restart). A value that must not be rotated is kept by setting
  `otelCredentials.password` yourself.
  **Collector pods roll by themselves on a changed login (otel-collector-daemonset `0.1.57`, otel-collector-deployment `0.3.33`,
  otel-collector-tailsampling `0.1.26`):** the pod template carries `checksum/clickhouse-credentials`, 16 hex characters of
  sha256 over `otel-credentials:`, the Secret's uid and the value of the key the collector's `CH_PASSWORD` entry names (`password` by default; another key of the same or another Secret is read as it is named, and a key the Secret lacks leaves `unset`) as the API serves it (the audit collector of the node-agent chart
  too). It depends on the uid and that value alone, not on the Secret's resourceVersion or other keys, so it is the same on every reconcile until the password
  changes (the uid keeps a password an operator chose from being guessable offline from a pod; a deleted and recreated Secret rolls the pods once). `lookup` answers nothing in `helm template`, a dry run or a diff without a cluster, and nothing before the Secret exists:
  the annotation is then the constant `unset`, so an offline render is stable; a reconcile with a cluster after one without changes it once
  (the pods roll once). **On a fresh install** the collector charts can render before this chart's Secret exists (the installer applies several
  components in one pass), so the pods start with `unset` and roll once more at the collector chart's next reconcile, when the Secret is there and the
  annotation becomes the real fingerprint. That second roll is harmless (the pods came up with the right login either way, because the login is read from
  the Secret at start) and happens once; an operator who sees a new ReplicaSet minutes after an install is seeing exactly this. The fingerprint is read when the collector chart is rendered, so a rotation by this chart reaches the
  pods at the collector chart's next reconcile; until then the old pods keep the old login, and the manual `rollout restart` above is
  the way to do it at once. `tests/collector-child-pss-kind.py` proves the annotation, a reconcile that changes nothing, and a roll on a changed password.
- **The `default` switch** (`0.1.68`): `global.clickhouseDefaultUser.closed`, `false` until `0.1.111`, **`true` from `0.1.112`**. OPEN
  (`false`): `default` as it has been, any host, all privileges, and it asks for no password (its hash is
  that of the empty string, so a client that sends a non-empty password is refused, 516). CLOSED (`true`):
  the password in Secret `clickhouse-default-password` (`username`, `password`, `password_sha256_hex`,
  generated once and kept like every chart user's), only from localhost (`::1` and `127.0.0.1`: an IPv4
  client is matched as `::ffff:127.0.0.1`, which `::1` does not cover, so both are listed),
  `GRANT ALL ON *.*` without `GRANT OPTION`, one grants item. Turn it on only after `system.query_log`
  shows no `default` query from a network address. It sits under `global` because clickstack renders the
  ClickHouseCluster spec through `tpl` in its own context; the switch changes only leaf values of
  `users.default` (the `@from_env` name, the networks, the grant statement), and both hash variables are
  always on the pod, so flipping it is a users.d hot reload with no ClickHouse restart. `0.1.68`'s own
  upgrade adds `CLICKHOUSE_USER_DEFAULT_SHA256_OPEN` to the pod and rolls ClickHouse once. `default` is
  declared with `@replace`: merged with the operator's own `default` (no_password) ClickHouse would see two
  password kinds and not start. With CLOSED, `kubectl exec ... clickhouse-client` needs `--user exec_reader`
  (reads) or the Secret's password.
- **In-pod reads** (`0.1.58`): `kubectl exec <clickhouse pod> -c clickhouse-server -- clickhouse-client --user exec_reader`.
  No password, accepted only from inside the pod (a port-forward counts as inside). SELECT on `default` and
  `system`, SHOW ACCESS, 30 s, 4 threads, 4 GiB, 8 at a time; `--readonly=1` is accepted. Use it instead of
  `default`, which the `0.1.68` switch can close.
- **Portal endpoint** (`0.1.57`): Secret `clickhouse-portal-endpoint` in the release namespace, with
  `server-url`, `username` and `password` of `snowplow_reader`, the shape snowplow reads an `endpointRef`
  in. The portal chart names it; nothing else reads it. The password is the user's own Secret's. The address can be
  https, with the CA in the key `certificate-authority-data`: `clickhouseEndpoints` (`0.1.148`, off by default), one switch for this Secret and
  one for `clickhouse-sandbox-endpoint`, see [clickhouse-tls](clickhouse-tls.md#the-readers-with-a-secret).
- **Portal reader users** (`0.1.41`): `sse_proxy` (profile `portal_reader`, SELECT on
  `otel_logs` and `krateo_audit`) and `snowplow_reader` (profile `portal_reader_snowplow`, SELECT
  on `otel_logs`, `otel_traces`, `otel_metrics_gauge`, `otel_metrics_sum`,
  `otel_metrics_histogram`, `krateo_audit` and, from `0.1.57`, `krateo_slo_daily`; from `0.1.78` also the five `krateo_portal_*` rollup tables of krateo-portal-rollup, see [portal-rollups](portal-rollups.md); from `0.1.129` `krateo_audit_page` and `page_check` and from `0.1.145` `krateo_audit_page_state`, from `0.1.146` `page_check_3` (in `0.1.145` `page_check_2`), see [audit-page-table](audit-page-table.md); from `0.1.143` `otel_traces_trace_id_ts`, the ids, start and end of each trace, which shows nothing that `otel_traces` does not), under
  `clickstack.clickhouse.cluster.spec.settings.extraUsersConfig`. Both profiles set `readonly: 2` and
  cancel-on-close, with constraints so a query can't raise the limits: `portal_reader` 8 s, 2 threads,
  16 at a time; `portal_reader_snowplow` 15 s (9 s from `0.1.120`: snowplow's page step waits 10 s and then answers 504, and a 5xx GET is sent once more, so ClickHouse must stop first), 4 threads, 16 at a time (8 s, 2 and 8 up to `0.1.56`), and from `0.1.120` it holds an answer
  back until the query has finished (`http_wait_end_of_query: 1`, `http_response_buffer_size: 4194304`: up to 4 MiB in memory, more in a temporary
  file), so a query stopped by its time limit gives a clean 408 instead of a 200 whose JSON breaks off. From `0.1.139` it also writes out two of the server's
  defaults, `http_write_exception_in_output_format: 0` and `timeout_overflow_mode: throw`, so a new default cannot change that.
  Each password hash comes from
  `containerTemplate.env` (`@from_env`), so overriding `containerTemplate.env` through
  componentValues must repeat the chart's two entries, or the render fails. Grants stay ONE
  statement per user (see `clickhouse-disk-full.md`).
- **Lockdown users** (`0.1.42`): one user per remaining client of `default`, `app` and
  `otelcollector`, added beside the portal readers, each with a profile, ONE per-table GRANT
  statement, a generated Secret `clickhouse-<user>-credentials` (keys `username`, `password`,
  `password_sha256_hex`) and its `containerTemplate.env` entry. No client uses them yet; each moves
  in its own change.

  | User | Profile | Grants |
  |---|---|---|
  | `analyst` (ad-hoc queries) | `analyst`: readonly=2, 30 s, 4 threads, 4 GiB, 4 at a time | SELECT on the seven `otel_*` tables and `krateo_audit`; since `0.1.48` also `cmp.health_records` and `showback.usage_records`; since `0.1.112` also `krateo_slo_daily` and `krateo_maintenance_windows` |
  | `mcp_reader` (clickhouse-mcp-server) | `mcp_reader`: readonly=0 (the client sends readonly=1 per query), 30 s, 2 threads, 2 GiB, 4 at a time | SELECT on `otel_logs`, `otel_traces`, `otel_metrics_gauge/sum/histogram`; telemetry only |
  | `nightly_reader` (nightly-review) | `batch_reader`: readonly=2, 60 s, 2 threads, 2 at a time | SELECT on `otel_logs` |
  | `audit_sealer` (audit-worm seal) | `default` | SELECT on `krateo_audit`; SELECT, INSERT, CREATE TABLE on `krateo_audit_worm`, `krateo_audit_seal` and (`0.1.108`) `krateo_audit_checkpoint` and `krateo_audit_signer_state`; CREATE VIEW on `krateo_audit_worm_mv`; (`0.1.116`) ALTER MODIFY SETTING on `krateo_audit_seal` only (the table's deduplication window; no row, column, key or TTL) |
  | `audit_verifier` (audit-worm verify) | `audit_readonly`: readonly=2 | SELECT on the three audit tables and (`0.1.108`) on `krateo_audit_checkpoint`, `krateo_audit_signer_state` and `krateo_audit_export`; SHOW TABLES on `krateo_audit_worm_mv` |
  | `audit_exporter` (audit-worm export, `0.1.108`) | `default` | SELECT on `krateo_audit_worm`, `krateo_audit_seal` and `krateo_audit_checkpoint`; SELECT, INSERT, CREATE TABLE on `krateo_audit_export`, its only writable table; since `0.1.113` also SELECT on `krateo_audit_export_verify`, which it reads and never writes. Secret `clickhouse-audit-exporter-credentials`. Nothing on `krateo_audit`. Adding it rolls ClickHouse once |
  | `audit_export_verifier` (independent check of the export, `0.1.113`) | `default` | SELECT on `krateo_audit_export`; SELECT, INSERT, CREATE TABLE on `krateo_audit_export_verify`, its only writable table. Secret `clickhouse-audit-export-verifier-credentials`. It cannot write the export table or an audit table. Adding it rolls ClickHouse once |
  | `audit_export_reader` (a check outside the chart, `0.1.113`) | `audit_readonly`: readonly=2 | exactly one grant: SELECT on `krateo_audit_export`. Secret `clickhouse-audit-export-reader-credentials`. It cannot read `krateo_audit`, `krateo_audit_worm` or `krateo_audit_export_verify` |
  | `maintenance_sync` (maintenance-window sync, `0.1.109`) | `default` | SELECT, INSERT on `krateo_maintenance_windows`, the one table it writes (created by `chart_ddl`). Secret `clickhouse-maintenance-sync-credentials`. Adding it rolls ClickHouse once. `hyperdx` also reads that table, and `chart_ddl` may CREATE it |
  | `security_writer`, `security_reader`, `security_check` (`0.1.134`) | `default`, `audit_readonly`, `default` | the logins of the table for security logs: INSERT on it; SELECT on it; the definer of its check view (localhost only). With `global.securityLogReads.enabled` (`0.1.144`) `security_reader` reads the check table only, people get a login of their own, and `security_check` and `chart_ddl` read sixteen columns of `system.query_log`. See [security-log-table](security-log-table.md#who-read-the-table). Adding them rolls ClickHouse once |
  | `backup` (native BACKUP, `0.1.112`) | `backup`: readonly=0, 6 h (not raisable), 4 threads, 2 GiB, 8 at a time (2 in `0.1.112`) | BACKUP and SELECT on `showback.*` and on `krateo_audit`, `krateo_audit_seal`, `krateo_audit_worm` and `krateo_audit_checkpoint` and, since `0.1.113`, `krateo_audit_export` and `krateo_audit_export_verify` (the records that decide which copy in the bucket is genuine; not `krateo_audit_signer_state`); READ and WRITE on S3; SELECT on `system.backups`. Secret `clickhouse-backup-credentials`. Valid before `showback` exists. **READ, WRITE ON S3 cannot be limited to a bucket**: this user may use the `s3()` functions on any URL. It cannot INSERT, ALTER, DROP, CREATE or TRUNCATE, reads no other table and cannot BACKUP another one. Adding it rolls ClickHouse once. |
  | `otel_writer`, and since `0.1.138` `otelcollector` with the same rights (for the collectors; the charts' default login is still `otelcollector`) | `default` | SELECT, INSERT, CREATE TABLE on the eight `otel_*` tables (with `otel_traces_trace_id_ts`) and `krateo_audit`; CREATE VIEW on `otel_traces_trace_id_ts_mv`. Nothing on `krateo_audit_worm`/`_seal` |
  | `hyperdx` (HyperDX UI and alerts) | `hyperdx`: readonly=2, 60 s | SELECT on the five telemetry tables `mcp_reader` reads and on `krateo_audit`, on `krateo_maintenance_windows` (`0.1.109`) and on `system.data_skipping_indices` |
  | `slo_rollup` (krateo-slo-rollup, off by default) | `default` | SELECT on `otel_metrics_sum/histogram`; SELECT, INSERT, CREATE TABLE, ALTER MODIFY TTL on `krateo_slo_daily`; CREATE VIEW on `krateo_slo_daily_mv`; since `0.1.110` also SELECT on `krateo_maintenance_windows`, ALTER ADD COLUMN and ALTER MODIFY ORDER BY on `krateo_slo_daily` (the one in-place migration of krateo-slo-rollup 0.1.9) and DROP VIEW on `krateo_slo_daily_mv` |
  | `portal_rollup` (krateo-portal-rollup, `0.1.78`, off by default) | `default` | SELECT on `otel_logs`, `otel_metrics_gauge`, `otel_metrics_histogram`; SELECT, INSERT, CREATE TABLE, ALTER DELETE, ALTER MODIFY TTL on each of the five `krateo_portal_*` rollup tables (see [portal-rollups](portal-rollups.md)); SELECT, INSERT, CREATE TABLE on `krateo_portal_rollup_state`; CREATE VIEW on each `<table>_mv` |
  | `llm_usage_writer` (krateo-llm-usage-writer, `0.1.83`, off by default) | `batch_reader`: readonly=2, 60 s, 2 threads, 2 at a time | ONE grant: SELECT on the view `llm_usage.gateway_cost` (three columns of the gateway's priced lines); nothing on `otel_logs`. See [llm-usage-writer](llm-usage-writer.md) |
  | `llm_usage_ddl` (the view's definer, `0.1.83`) | `default` | ONE statement: CREATE VIEW on `llm_usage.*` and SELECT on the columns `Timestamp`, `TimestampTime`, `ServiceName`, `ScopeName`, `LogAttributes`, `TraceId`, `SpanId` of `otel_logs` (`ScopeName` since 0.1.100, `Timestamp` since 0.1.143); the writer chart's initContainer creates the view as it |
  | `showback_app` (the showback service, `0.1.84`) | `default` | ONE statement: CREATE DATABASE, CREATE TABLE, CREATE DICTIONARY, DROP TABLE, DROP DICTIONARY, SELECT, INSERT, OPTIMIZE, ALTER MODIFY TTL, ALTER ADD COLUMN (`0.1.104`: showback 0.10.0 adds columns to the tables it already created, at startup), ALTER MODIFY ORDER BY and ALTER VIEW MODIFY QUERY (`0.1.111`: showback 0.13.x's startup migrations 019 and 016 on a database made by 0.12.x), dictGet and SYSTEM VIEWS on `showback.*`, and SYSTEM RELOAD DICTIONARY `ON *.*`: ClickHouse 26.10 refuses that one on a database (`INVALID_GRANT`, "cannot be granted on the database level"), so it cannot be scoped to `showback.*`. Nothing on `default.otel_logs`, `krateo_audit`, `llm_usage` or `system.*`. Secret `clickhouse-showback-credentials` (keys `username`, `password`, `password_sha256_hex`); the service stops using `default` once it reads it. Adding it rolls ClickHouse once |

  **A BACKUP that runs longer than the `backup` profile's 6 hours is killed.** `max_execution_time` is 21600 and the profile does not let a
  query raise it, and it bounds a `BACKUP` in both forms: a synchronous one fails with code 159 (`TIMEOUT_EXCEEDED`), and an `ASYNC` one
  returns its id with `CREATING_BACKUP` and then ends as `BACKUP_FAILED` with code 159 in `system.backups.error` (measured against ClickHouse
  26.10.3.7 with a 0.001 s limit by `tests/clickhouse-users-docker.py`, which prints both as `FINDING` lines). The limit and
  the backup Job's `activeDeadlineSeconds` belong together: if one is changed the other changes with it. A backup that needs longer means
  splitting the tables across runs, not raising the limit in a query.

  `otel_writer` needs SELECT on `otel_traces` and `krateo_audit`: the two materialized views have no
  definer and push with the inserter's rights, so without it the source row commits and the view's
  copy is refused. `clickhouse-default-password` and `CLICKHOUSE_USER_DEFAULT_SHA256` have shipped
  since `0.1.42`; `0.1.68` reads them (see the `default` switch below).
  `tests/clickhouse-users-docker.py` (workflow `check-clickhouse-users`) checks the rendered config
  and loads it into ClickHouse 26.10.3.7.
- **`usage_collector` and the `cmp` database** (`0.1.47`): the user for the CMP team's cmp-usage-collector,
  profile `default`, ONE grant statement, `GRANT INSERT, CREATE TABLE ON cmp.health_records`. The
  collector runs `CREATE TABLE IF NOT EXISTS cmp.health_records` and inserts; it can't read the
  table back, create a database or reach `default`. Its Secret is
  `clickhouse-usage-collector-credentials`, read by `CLICKHOUSE_USER_USAGE_COLLECTOR_SHA256` alone
  (the render fails if another variable reads it). The platform creates `cmp`, through
  the schema Job (`0.1.99`, see "The ClickHouse schema" below): `CREATE DATABASE IF NOT EXISTS cmp ENGINE = Atomic`, applied on an install or
  upgrade and re-checked by the CronJob (until `0.1.98` it was `settings.extraConfig.startup_scripts`; the same list also creates the
  `llm_usage` database, see [llm-usage-writer](llm-usage-writer.md)). Nothing here is meant to be overridden:
  the user, Secret and database names are fixed.
- **`gateway-writer`, the host OTLP gateway's user** (`0.1.85`): profile `default`, ONE grant statement,
  `GRANT INSERT ON default.otel_metrics_gauge, INSERT ON default.otel_metrics_sum, INSERT ON default.otel_metrics_histogram`.
  It is the credential of `otel-collector-gateway` ([gateway.md](gateway.md)): no SELECT, no CREATE (the gateway runs
  with `create_schema: false`), nothing on logs, traces, `krateo_audit` or the exponential-histogram and summary
  tables. Secret `gateway-writer` (same keys as the others), read by `CLICKHOUSE_USER_GATEWAY_WRITER_SHA256` alone.
  A new `containerTemplate.env` variable: taking `0.1.85` restarts ClickHouse once.
- **`sandbox-reader`, the sandbox verdict handler's user** (`0.1.85`): profile `sandbox_reader` (readonly 2, 10 s, 2 threads,
  20 million rows and 2 GiB read, 512 MiB, 8 concurrent queries, constraints that refuse a raise), ONE grant statement,
  `GRANT SELECT ON default.otel_metrics_gauge, SELECT ON default.otel_metrics_sum, SELECT ON default.otel_metrics_histogram`,
  and a row filter (`databases`) that shows it only the `krateo.usage.` rows of the histogram table. Secret `sandbox-reader`
  (same keys as the others), read by `CLICKHOUSE_USER_SANDBOX_READER_SHA256` alone, and Secret `clickhouse-sandbox-endpoint`
  (`server-url`, `username`, `password`) for the platform's verdict Job. It is rendered in the release namespace, or, with
  `sandboxVerdict.endpointSecret.namespace` set (`0.1.88`), only in that namespace, which must already exist (the chart does not create it;
  [sandbox-verdict.md](sandbox-verdict.md)). `sandbox-reader` stays in the release namespace.
  It is the only user of `GET /sandbox-verdict` ([sandbox-verdict.md](sandbox-verdict.md)), the `http_handlers` rule next to `/events`.
- **The collectors' user has rights per table** (`0.1.138`): `otelcollector`, the login of the three collector charts, holds exactly
  `otel_writer`'s statement (the row above) in place of upstream's one on `default.*`. ClickHouse reloads the users' file without a restart, and the
  collectors keep their login and password. An installation that sets `users.otelcollector.grants` itself keeps its own list whole; one that lets this login
  use other tables has to repeat the chart's statement with those tables added. The schema Job and CronJob look at the two views behind the collectors'
  tables (`krateo_audit_worm_mv`, `otel_traces_trace_id_ts_mv`): neither names a `DEFINER`, and one that names `otelcollector` ends the run red
  (step `report-collector-user-views`, which changes nothing). Then give the view another definer, a user with `SELECT` on the view's source and `INSERT`
  on its target: `ALTER TABLE default.<view> MODIFY SQL SECURITY DEFINER DEFINER = <user>`. To look before an update, as a user that can see both views:
  `SELECT name, extract(create_table_query, 'DEFINER = (\\S+)') AS owner FROM system.tables WHERE engine = 'MaterializedView'` (empty: no definer).
- **`billing-mv-definer`, the billing views' definer** (`0.1.85`): profile `default`, ONE grant statement,
  `GRANT SELECT ON default.otel_metrics_gauge, SELECT ON default.otel_metrics_sum, INSERT ON showback.usage_records, INSERT ON cmp.health_records`.
  The three materialized views in [billing-views.md](billing-views.md) run as it. Secret `billing-mv-definer` (same keys as the others),
  read by `CLICKHOUSE_USER_BILLING_MV_DEFINER_SHA256` alone. `networks` limits it to `::1` and `127.0.0.1` (two `ip` items): it is only a
  DEFINER and never logs in. `gateway-writer` runs under the new profile `ingest`
  (`default` plus `materialized_views_ignore_errors = 1`); `otel_writer` (for the collectors; the charts' default login is still `otelcollector`) stays on `default`, and the host collectors' metrics exporter sets the
  same value on its own connection (see [billing-views.md](billing-views.md)). The schema Job also creates the database `showback` and the two target tables
  `IF NOT EXISTS`, ahead of the views.
- **`chlog-writer`, the tenant log shipper's user** (`0.1.63`): profile `default`, ONE grant statement,
  `GRANT INSERT ON default.otel_logs`. It is the credential of otel-collector-daemonset's `tenantShipper`
  preset, which inserts a child's own pod logs into the child's ClickHouse: no SELECT, no CREATE (the
  shipper runs its exporter with `create_schema: false`; the child's own collector created `otel_logs`),
  nothing on the other telemetry tables or `krateo_audit`. `tests/clickhouse-users-docker.py` proves it
  against the real `otel_logs` DDL: INSERT works, and SELECT, CREATE TABLE, CREATE DATABASE, ALTER,
  TRUNCATE, DROP and INSERT into `krateo_audit` or a metrics table are each refused with 497. Its
  Secret is named `chlog-writer`, not `clickhouse-<user>-credentials`, on purpose: vcluster syncs it to
  the host as `<name>-x-<namespace>-x-<cluster>` and hashes the name past 63 characters, so a short name
  stays readable by name. Same keys as the other users' Secrets, read by
  `CLICKHOUSE_USER_CHLOG_WRITER_SHA256` alone. A new `containerTemplate.env` variable: taking `0.1.63`
  rolls ClickHouse once on every instance, the platform's and each child's.
- **`analyst` reads the CMP contract tables** (`0.1.48`): its one GRANT statement adds
  `SELECT ON cmp.health_records` (cmp-usage-collector's health rows) and
  `SELECT ON showback.usage_records` (showback's usage), for ops reading per-tenant health and usage.
  Since `0.1.112` the same statement also ends with `SELECT ON default.krateo_slo_daily, SELECT ON
  default.krateo_maintenance_windows` (the SLO rollup and the declared maintenance windows; read only).
  Nothing else in `cmp` or `showback`, no sealing tables, no `system.query_log`. `showback` exists
  only where the showback component is installed: ClickHouse loads the grant without the database,
  and it applies once showback creates the table. Every user's grants, rendered and as `SHOW GRANTS`
  prints them, are pinned byte for byte in `tests/fixtures/clickhouse-users-grants.json`, so a grant
  change shows up in that file's diff.
- **The `/events` HTTP handler** lives under
  `clickstack.clickhouse.cluster.spec.settings.extraConfig.http_handlers` — NOT a ConfigMap.
  The operator merges `settings.extraConfig` into `/etc/clickhouse-server/config.d/`. The
  rule set declares `GET /events?composition_id=<uid>` (a `predefined_query_handler` over
  `otel_logs`, filtered to `telemetry.source = 'k8s-events'` and the
  `krateo.io/composition-id` attribute) **plus re-declared defaults** — `/ping`,
  `/replicas_status`, `/metrics`, and the catch-all `/` `dynamic_query_handler` — because
  once `http_handlers` is defined ClickHouse stops serving its default routes (operator
  probes would fail without them).
- `settings.extraConfig` also carries the **3-day system-log TTLs**
  (`query_log`/`text_log`/`metric_log`/`part_log`/`asynchronous_metric_log`/`trace_log`) —
  retention-incident fix, do not remove (see Gotchas).

### The ClickHouse schema: the schema Job and CronJob (`0.1.99`)

Until `0.1.98` the chart created its ClickHouse schema in `extraConfig.startup_scripts`. ClickHouse runs all startup scripts in ONE try/catch:
the first statement that throws (on one install, `NOT_A_LEADER` from the Replicated `default` database during start-up) skips every later
one, the server starts anyway, and nothing runs them again before the next start. The `showback` database, `showback.usage_records`,
`cmp.health_records`, the three billing views and `llm_usage` were never created there. Now:

- **What.** The `cmp`, `showback` and `llm_usage` databases, the seven collector tables with their deduplication window (and the `TimestampTime`
  column of `otel_logs`), `showback.usage_records`, `cmp.health_records` and the three billing views, from `files/clickhouse-schema.yaml`. Each
  step has a statement and a guard (a `SELECT` on `system.databases`, `system.tables` or `system.columns` that returns 1 while the step is
  still to run). A run against a complete schema issues SELECTs only and writes nothing to the Replicated `default` database's DDL log.
- **Job.** `templates/clickhouse-schema.yaml` renders a ConfigMap (one `<n>-<step>.sql` and `.guard.sql` per step, and `apply.sh`), a Job and a
  CronJob. The Job is a plain Job, not a Helm hook: this chart is installed by composition-dynamic-controller through the helm library, where
  a hook is not part of the release manifest the controller compares, runs inside the reconcile and is deleted by its policy. A plain Job is in the
  manifest and removed with the release. Its name carries a hash of the ConfigMap content, the whole pod (since `0.1.148`; before, the image, the address and the two limits) and the chart version
  (`krateo-observability-clickhouse-schema-<hash>`): an upgrade that changes any DDL, a value of the pod or the chart version renders a NEW Job (a
  Job's pod template is immutable) and Helm deletes the previous one; a reconcile that changes nothing renders the same Job. No TTL deletes it.
- **One change at a time** (`0.1.140`). An install or upgrade starts its Job while a run of the CronJob may still be at work. Every statement that changes the
  schema therefore carries a fixed query id, and ClickHouse refuses a second query with the id of one that is still running: the other run waits and asks
  the step's guard again. A change of the schema takes seconds: when one is still running after 10 minutes of waiting, the steps that need the id fail and the
  Job is red, and the last lines of its log give the query that shows the statement. The Audit page's fills have an id of their own ([audit-page-table](audit-page-table.md), "Two runs at the same time"). It holds on one
  ClickHouse server, and between runs of `0.1.140` or later. During the upgrade to `0.1.140` a view can
  have its previous definition until the next run of the CronJob.
- **Applier.** Each step is applied on its own. A guard or statement that fails is retried with a doubling backoff (5 s, at most 60 s, 12
  attempts), which covers a ClickHouse that is still starting or rolling and a transient error such as `NOT_A_LEADER`; `ACCESS_DENIED` and
  `SYNTAX_ERROR` are not retried. A step that still fails does not stop the others; the run ends with `schema: FAILED step <n>-<name>` for
  each, followed by `schema: last answer for step <n>-<name>: <the server's text>` (400 characters, anything after "password" masked), and exits 1, so the Job and
  `kubectl logs` show which statement failed and why.
- **CronJob.** The same pod every `schemaApplier.cronjob.schedule` (default every 15 minutes, `concurrencyPolicy: Forbid`): it recreates what a
  ClickHouse on a fresh data volume lacks, finishes a step the Job could not, and creates a view whose source table appeared later (with window
  0 the collectors' tables come from their exporters).
- **User.** `chart_ddl`, Secret `clickhouse-chart-ddl-credentials` (generated once and kept, like every other user's; no password in values),
  profile `default`, ONE grants statement: `CREATE DATABASE` on the three databases, `CREATE TABLE`, `ALTER ADD COLUMN` and `ALTER MODIFY
  SETTING` on the seven collector tables, `CREATE TABLE` on the two targets, `CREATE VIEW`, `ALTER VIEW MODIFY QUERY` and `ALTER MODIFY COMMENT`
  on the three views, `SET DEFINER` on `billing-mv-definer`, and (`0.1.109`) `CREATE TABLE` on `krateo_maintenance_windows`. ClickHouse also requires of whoever creates a view `SELECT` on its source tables
  and `SELECT` and `INSERT` on its target (checked on 26.10.3.7). No `DROP`, `TRUNCATE`, `ALTER DELETE`, grant option or access to `krateo_audit`.
  Since `0.1.138` also `SHOW TABLES` on the view `krateo_audit_worm_mv`, to read its definition.
- **The seal table** (`0.1.140`). `krateo_audit_seal`, which krateo-audit-worm makes, can take four more columns: `seal_form`, `newest_ns`,
  `period_days` and `earlier`. The step `columns-krateo_audit_seal` adds them when the table exists and lacks one. `chart_ddl` may add these four
  and no other, and can read or change no row. The Job waits for that right and fails without it; while the table does not exist, its last
  line counts the step as `not yet`.
- **Fresh install.** Nothing about the schema needs a server restart: the Job creates the collector tables, or finds the exporters', and creates
  the views in the same run when their sources exist (the CronJob picks up the rest). The collectors' exporters retry until a table exists.
- **Values.** `schemaApplier.enabled` (bool, `true`; `false` renders neither object), `schemaApplier.cronjob.enabled` (bool, `true`),
  `schemaApplier.cronjob.schedule` (string, `"*/15 * * * *"`).

### How long the tables keep their rows: `global.otelRetention`

Days, written into the TTL of a table when the schema Job creates it. The expiry of a table that already exists is never changed.

| Key | Default | Tables |
|---|---|---|
| `days` | 7 | `otel_logs`, `otel_traces`, `otel_traces_trace_id_ts` and the five `otel_metrics_*` tables |
| `auditDays` | 732 | `krateo_audit`; keep it equal to the retention of krateo-audit-worm |
| `healthDays` (`0.1.132`) | 400 | `cmp.health_records`, counted from `checked_at` |
| `securityLogDays` (`0.1.134`) | 732 | `krateo_security.krateo_security_logs`, class A; only with `securityLogs.enabled` ([security-log-table](security-log-table.md)) |
| `securityLogOrdinaryDays` (`0.1.134`) | 180 (366 before `0.1.144`) | the same table, class B |

Health records expire after `global.otelRetention.healthDays` (400 days by default) in new installations. A `cmp.health_records` that exists without
that expiry, or with another one, stays as it is: the schema Job, and the CronJob once a day, write one line that begins with
`schema: WARN table cmp.health_records:`, with the expiry found, the one expected and the statement that sets it, and ends without an error. The
statement deletes the rows that are older, so it is for a person to run, as a user that may alter the table. From `0.1.139` the same runs write a line about `krateo_audit` when its
limit is not `auditDays` (not with `auditPage.enabled: false`), without a statement: [audit-retention](audit-retention.md). `krateo_security_logs` has its own line too; `days` has none.
The CronJob writes it in the first run of a UTC day; the last line of its other runs ends with `not as expected 1 (named once a day)`. That holds for a
`schemaApplier.cronjob.schedule` of the form `*/N * * * *`, like the default; with any other schedule every run writes the line.

### Maintenance windows (`0.1.109`)

`maintenanceSync` renders a CronJob that copies the declared `MaintenanceWindow` objects into `krateo_maintenance_windows` (made by the schema applier)
for the maintenance-aware SLO statements and the dashboard's six maintenance tiles; the whole behaviour and the manual recompute are in
[maintenance-windows.md](maintenance-windows.md). Values: `maintenanceSync.enabled` (bool, `true`), `.schedule` (`"*/5 * * * *"`),
`.activeDeadlineSeconds` (`120`), `.kubeApi` (`https://kubernetes.default.svc`), `.resources`. The CronJob is named `<release>-maintenance-sync` (0.1.138; before, the
namespace stood in front, so an upgrade or a step back replaces the CronJob). Kubernetes takes at most 52 characters for a CronJob: a release name of more than 35 characters is refused at render. `sre-kubernetes-events-missing` waits for the
event of its Job, see [alerts.md](alerts.md), "An event the platform makes by itself". **It creates cluster-scoped RBAC**, the chart's first: a
ClusterRole and ClusterRoleBinding named `<namespace>-<release>-maintenance-sync` granting `list` on `maintenancewindows.observability.krateo.io` and
nothing else, so the identity that installs the release needs `create` on `clusterroles` and `clusterrolebindings`. Where it may not, set
`maintenanceSync.enabled: false`: no ServiceAccount, ClusterRole, binding, ConfigMap or CronJob renders and the six tiles are left out. The tiles are also
left out with `schemaApplier.enabled: false`, because the table is made there; after an upgrade they need the first schema run. ClickHouse gains the user
`maintenance_sync` (one grant, SELECT and INSERT on the table) and rolls once. Since `0.1.110` the pass retries a ClickHouse connection error, a table not yet
there and an unreachable Kubernetes API inside the pass, bounded by `maintenanceSync.activeDeadlineSeconds` (the CronJob passes it to the script as
`MW_DEADLINE_SECONDS`), and `snowplow_reader` also reads the table (SELECT), which the portal's maintenance-aware statements need.

### Retried inserts are dropped: `global.otelDedup` (`0.1.87`)

A collector retries an insert whose reply it never saw. If ClickHouse had already committed it, the rows were stored twice. The MergeTree
table setting `non_replicated_deduplication_window` makes a table remember the hash of its last N insert blocks and drop a block it has
already stored. The chart sets it on the seven tables the collectors' ClickHouse exporters write in `default`: `otel_logs`, `otel_traces`,
`otel_metrics_gauge`, `otel_metrics_sum`, `otel_metrics_histogram`, `otel_metrics_exponential_histogram`, `otel_metrics_summary`.
`krateo_audit`, `krateo_audit_seal`, `krateo_audit_worm` and every other `krateo_*` table are not touched.

**How.** The schema Job (the next section) creates each of the seven tables with
`CREATE TABLE IF NOT EXISTS`, the exporter v0.158.0's own DDL for our settings (ttl 168h, MergeTree, the text indexes it picks on
ClickHouse 26.2 and later) with the setting added to its SETTINGS clause, and runs `ALTER TABLE ... MODIFY SETTING` on a table whose live
setting differs from the window. A fresh install gets the tables with the window (or, if a collector's exporter was first, its own table, which
the Job then alters: the exporter's `create_schema` is the same `CREATE ... IF NOT EXISTS`); an existing install keeps its table and gets the
setting from the Job that its upgrade renders. They come before the billing views, whose guards need the metric tables. `tests/otel-dedup-window-docker.py` compares `SHOW CREATE TABLE` of the real exporter's tables with the Job's and fails on any
difference other than the setting and the ones it names (`ACCEPTED`: where the DDL of the 0.167.0 exporter differs from the tables the Job makes, which stay as
they are), so a collector bump that changes the exporter's DDL is caught: name the difference there, or change `files/clickhouse-schema.yaml`.

| Key | Default | Effect |
|---|---|---|
| `global.otelDedup.window` | `30000` | Insert blocks each table remembers. `0` renders none of these steps (the `otel_logs` CREATE, with window 0, and its column step stay): no other table is created here and no setting touched; an applied setting stays. |

**Sizing.** The window counts insert blocks, not seconds. It must cover every insert into one table within the exporter's retry horizon,
`retry_on_failure.max_elapsed_time` (300 s in every collector chart):

    window = writers x (horizon / minimum flush interval) x 2

`writers` is the collector pods that insert into the table, `horizon` is 300 s, and `minimum flush interval` is the shortest gap between two
inserts of one writer: 200 ms, the batch processor's default timeout (the tail sampler runs `batch: {}`; the other collectors set 5 s, which
only lowers the real need; since otel-collector-daemonset 0.1.64 and tailsampling 0.1.29 the exporters batch themselves, flushing at 1 MiB or after 5 s, and a writer would have to produce more than 5 MiB a second into one table to flush faster than every 200 ms). The 2 is headroom. A production cluster runs 5 writers (3 daemonset agents, 1 deployment collector, 1 tail sampler, on 3
nodes): `5 x (300 / 0.2) x 2 = 5 x 1500 x 2 = 15000`. The default, 30000, covers a cluster about twice that (10 writers). Re-do the sum when
collectors are added or a collector's retry horizon or flush interval changes.

**Cost, per table.** About 67 bytes per block hash in memory (measured): 30000 blocks is about 2 MB, seven tables about 14 MB. The table's
deduplication log on disk is about 61 bytes per block (measured), about 2 MB per table, at most about twice that while ClickHouse rotates it.
Data, TTL and parts are untouched. Only a byte-identical block (same rows, same order, one insert) is dropped; a different block that shares
a row is stored whole.

### clickstack 3.8.0 (`0.1.65`)

`0.1.65` moves the subchart 3.5.0 -> 3.8.0 (HyperDX 2.39.1 -> 2.46.0) and nothing else. Released alone
so a regression has one cause; the dashboard provisioner followed in 0.1.67 (below).

- **What rolls.** HyperDX's Deployment only: the new image, and the checksum annotations 3.6.0 adds
  to its pod template (they roll it on any later change to `clickstack-config` or
  `clickstack-secret`). The ClickHouseCluster, KeeperCluster and MongoDBCommunity specs render
  identical to 0.1.64's, so ClickHouse, Keeper and MongoDB do not restart
  (`tests/clickstack-render.py --old`, and `tests/clickstack-upgrade-kind.py --expect-no-restart`).
- **Value paths deleted, because 3.6.0 refuses a render that sets them** (the 1.x keys): `clickstack.otel`,
  `clickstack.clickhouse.persistence`, `clickstack.mongodb.persistence`, `global.storageClassName`. None was
  read by 3.5.0 either, so none changes what runs. Anyone setting one in componentValues must drop it:
  the render fails and names the key.
- **PromQL off** (`clickstack.hyperdx.promql.enabled: false`). 3.7.0 turns it on by default; on our
  ClickHouse 26.10 it would add Prometheus remote write/read handlers and
  `allow_experimental_time_series_table` to `cluster.spec.settings` and restart ClickHouse. Our own
  `http_handlers` would drop its `/prometheus/api/v1` rule, so it would be half applied. Two
  leftovers upstream does not gate: `clickstack-config` gains `ENABLE_PROMQL` and
  `NEXT_PUBLIC_ENABLE_PROMQL` (both `false`), and `defaultSources` lists a PromQL source, which only
  a NEW install receives. The `app` ClickHouse user's grant gained `CREATE TEMPORARY TABLE ON *.*`
  in 3.7.0, also outside the PromQL switch; `values.yaml` repeats the old statement so the spec does
  not move.
- **`HDX_EXPORTER_ENABLED` stays upstream's `"false"`** (3.6.0: on only with a browser-reachable
  `NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT`). In app 2.46.0 it gates the Next.js server's own telemetry
  (service `krateo-observability-next`, new) and serving the HyperDX API key to the browser
  (`pages/api/config.ts:19`); turning it on would add that service and expose the key client-side. It does
  not gate the API and task processes' telemetry (the `krateo-observability` spans and metrics), which
  starts on `HYPERDX_API_KEY` (`api/src/telemetry.ts`) and keeps going to the unchanged endpoint
  (`http://$(HOST_IP):4318`, from `deployment.env`; installer#406(c)). `tests/clickstack-render.py` asserts the
  effective value, and the kind suite asserts those spans and metrics still reach a receiver on that port
  after the upgrade, that no `-next` traffic appears, and that `/api/config` returns no API key.
- **`ENABLE_PROMQL` and `NEXT_PUBLIC_ENABLE_PROMQL` (`false`) change only PromQL features:** the UI
  hides the PromQL source type, chart editor and onboarding paths; the external API refuses to create
  or update a PromQL source (`routers/external-api/v2/sources.ts:83`); PromQL tiles and PromQL ad hoc
  filters are not queryable; the bundled collector's migrate step skips the TimeSeries schema (that
  collector is disabled here).
- **The values key stays `hyperdx`.** 3.8.0 renamed it `clickstack` and still reads `hyperdx`, which
  wins where both are set; this chart's templates read `.Values.clickstack.hyperdx`. Moving it is a
  later, separate change.
- **The provisioner stayed off in 0.1.65.** 3.8.0's `dashboards.includeReleaseNamespace: false` lets
  the watcher and its grant be confined to one namespace (a Role and RoleBinding there, nothing in
  `krateo-system`); 0.1.67 turns it on in that form (above).
- `wait-for-mongodb-auth` runs `hyperdx:2.46.0`: the template refuses any other tag than the app's.

### The dashboard provisioner and the SLO dashboard (`0.1.67`)

`0.1.67` turns HyperDX's dashboard provisioner ON, in one form, and ships the dashboard "CMP performance
SLOs" through it (observability#243).

- **Scope.** `clickstack.hyperdx.dashboards`: `enabled: true`, `includeReleaseNamespace: false`,
  `namespaces: [krateo-dashboards]`. clickstack 3.8.0 renders a Role and RoleBinding in that namespace only
  (get/list/watch on configmaps), nothing in `krateo-system`, no ClusterRole; the `dashboard-watcher` sidecar
  watches that namespace only. `clickstack.hyperdx.serviceAccount.create: true`: HyperDX now runs as
  `krateo-clickstack` (it was `default`), so the app container also holds the read grant, in
  `krateo-dashboards` only. The sidecar and provisioner use upstream's defaults (128Mi limit; every team:
  `DASHBOARD_PROVISIONER_ALL_TEAMS=true`).
- **The namespace** `krateo-dashboards` is this chart's (`templates/slo-dashboard-namespace.yaml`) with
  `helm.sh/resource-policy: keep`, so an uninstall leaves it and its dashboards. Keep nothing else in it:
  the grant is on ALL configmaps there, and anyone who can write a labelled ConfigMap in it upserts a
  dashboard whose raw SQL runs as HyperDX's ClickHouse login (`app`).
- **The guard** (`templates/hyperdx-dashboards-guard.yaml`) allows exactly that form and refuses every
  other with a message naming the value: includeReleaseNamespace true or missing, the release namespace or
  `ALL` in scope, a second namespace, one other than `sloDashboard.namespace`, `rbac.create: false`, inline
  `configMaps`, `DASHBOARD_PROVISIONER_*` in `deployment.env`, no ServiceAccount, the dashboard on with the
  provisioner off. It reads both key spellings by calling clickstack's `normalizeValues` first.
- **The dashboard.** `sloDashboard.{enabled, namespace, name, connection}`; ConfigMap `krateo-slo-dashboard`
  (label `hyperdx.io/dashboard: "true"`, key `cmp-performance-slos.json`) rendered by
  `templates/_slo-dashboard.tpl`. Since 0.1.97 a markdown tile comes first (full width, 3 high; HyperDX
  displayType `markdown`, builder form with empty `source`/`where`/`select`) saying the portal's SLOs tab is the primary view
  and this dashboard the deep-dive; it has no URL, the portal's address being per install. Below it, twelve raw-SQL line
  tiles, in the order, titles and layout of the dashboard on a production cluster (their `y` shifted down by the text tile's 3); the twelfth (abandoned share per action) reads SAMPLED traces and is not an SLI. One CONNECTION
  variable `$conn`, seeded by name (`sloDashboard.connection`, "Local ClickHouse"): HyperDX resolves a
  connection by id or name in the browser, so no id is written. The tiles name their tables, so no source
  variable is needed. Each tile's query is the statement under its marker in
  `files/sli-span-metrics.sql`, the chart's copy of `ops/slo-alert/sli-span-metrics.sql` (a CI check holds
  them byte-equal; change the canonical file and copy it), with only comments, the final `;` and the
  window/bucket parameters changed. Since 0.1.77 the five p95 tiles and the two failure-share tiles are also wrapped
  as `SELECT <their own columns> FROM (<statement>) ORDER BY ts` (`cols` in the tile list), because the statements
  gained columns for the portal and HyperDX draws every numeric column of a SQL line tile as a series.
- **How HyperDX treats it.** Upserted by name every minute (`$set` of tiles, tags, filters, saved filter
  values): a UI edit to it is reverted, and a default time range cannot be shipped. It is never deleted: a
  removed ConfigMap leaves the dashboard, and a renamed one makes a second. A same-named dashboard made
  through the API coexists (two in the list); the provisioned one is `provisioned: true`. An invalid file is
  skipped with a warn log only (`Skipping invalid dashboard file`) and the pod stays Ready: look for that line.
- **Cumulative diagnostics.** Tiles "RUM attributes dropped" and "RUM spans dropped for their NAME" read
  snowplow's own counters, which are CUMULATIVE (AggregationTemporality 2, measured on a production cluster), so each
  bucket is an increase per series, not a sum.
- **RBAC on the platform.** The composition's controller creates these objects with the RBAC core-provider
  generates from the chart: it needs `namespaces` (create), Role/RoleBinding in `krateo-dashboards`,
  ServiceAccount in `krateo-system` and ConfigMap in `krateo-dashboards`. On a production cluster's controller for 0.1.62
  the base ClusterRole holds `namespaces` create and `roles`/`rolebindings` `*`, but its Role in `krateo-system`
  has no `serviceaccounts` and nothing grants configmaps in `krateo-dashboards`: check that the controller of
  the new version has them before pinning.

### clickstack 3.5.0 and HyperDX's dashboard provisioner (`0.1.49`)

`0.1.49` moves the subchart to clickstack 3.5.0 (HyperDX 2.39.1). Its new dashboard provisioner,
`clickstack.hyperdx.dashboards.enabled`, **stays `false`**, and
`templates/hyperdx-dashboards-guard.yaml` fails the render if a value turns it on.

Why: upstream's `effectiveNamespaces` helper always adds the release namespace to the provisioner's
scope, whatever `dashboards.namespaces` says. On, it grants HyperDX's ServiceAccount get/list/watch
on every ConfigMap in `krateo-system` (319 on a production cluster, authn's config among them): a Role there
with `namespaces: []`, a ClusterRole bound by a RoleBinding there and in each listed namespace with
`[ns, ...]`, a ClusterRoleBinding with `[ALL]`. RBAC can't select by label. Granting only a dedicated
namespace (`rbac.create: false`, the grant made elsewhere) fails too: the `dashboard-watcher`
sidecar is refused (403) on its first sync of `krateo-system`, exits and crash-loops, and the HyperDX
pod goes NotReady (kind, 2026-11-16). It comes on in a dedicated namespace once an upstream release
can leave the release namespace out (Diego, 2026-11-16); the guard then changes in the same version.

Off, upstream renders no ServiceAccount, Role, RoleBinding, ClusterRole or sidecar, and the HyperDX
pod keeps the namespace's `default` ServiceAccount, as in `0.1.48`.

For later, what upstream provides once on: a `dashboard-watcher` sidecar
(`quay.io/kiwigrid/k8s-sidecar:2.10.1`, set as `clickstack.hyperdx.dashboards.sidecarImage` since 0.1.112; the subchart defaults to Docker Hub) copies the `*.json` keys of ConfigMaps labelled
`hyperdx.io/dashboard: "true"` into an emptyDir at `/dashboards`, and HyperDX's `provision-dashboards`
task, a process in the app container, upserts each by `name` into every team each minute
(`DASHBOARD_PROVISIONER_ALL_TEAMS=true`; `DASHBOARD_PROVISIONER_TEAM_ID` in `deployment.env` would
pick one team), flagged `provisioned: true`, with the app's own `MONGO_URI`. It never deletes. Knobs:
`dashboards.{enabled, namespaces, rbac.create, sidecarImage, sidecarPullPolicy, configMaps,
resources}`; upstream also refuses `enabled` without `hyperdx.serviceAccount.create` or `.name`.
Upstream's sidecar limit, 64Mi, OOMKilled it within a minute of each start on kind (peak 95Mi,
steady 72-79Mi). Since 0.1.70 the chart sets `clickstack.hyperdx.dashboards.resources.limits.memory: 256Mi`
(requests 10m/64Mi and the cpu limit 50m stay upstream's): on a production cluster its own working set peaked at
112.6 MiB during the startup list (88% of upstream's 128Mi) and sits at 72.5 MiB.

Also from clickstack 3.5.0: the readiness probe reads `/ready` (503 until MongoDB is connected)
where it read `/health`; the default sources changed, which HyperDX applies only where none exist.
Upstream's `hyperdx.config.HYPERDX_OTEL_EXPORTER_TABLES_TTL` is overridden to empty (read only by the
disabled bundled collector). Upstream's operator logger field is not nulled: since 0.1.70
`clickhouse.cluster.spec.settings.logger` is the one definition of the server's log rotation
(`level: information`, `size: 100M`, `count: 5`, a 500MB ceiling; the clickhouse-operator 0.0.7 CRD's keys),
and `extraConfig.logger` (0.1.22) is gone, so there is exactly one logger section. Do not set `logger` in
`extraConfig` again.

**Helm 3 and Helm 4.** The platform renders the chart with Helm 3 (3.20). Helm 4.2 and later drop a
null in a parent chart's own `values.yaml` before the subchart's defaults merge in
([helm/helm#31979](https://github.com/helm/helm/pull/31979), reported as
[helm/helm#32132](https://github.com/helm/helm/issues/32132)), so a null there no longer deletes the
subchart's key. Since 0.1.54 `hyperdx.config.MONGO_URI` and `HYPERDX_OTEL_EXPORTER_TABLES_TTL` are
empty strings, not null, and render the same in both. Until 0.1.69 `settings.logger` was null, and under
Helm 4 the ClickHouseCluster spec got upstream's logger (information, 100M x 10) next to `extraConfig.logger`;
since 0.1.70 it is the explicit logger above and Helm 3 and Helm 4 render the chart identically.
`check-helm4-render` renders `krateo-observability` and `krateo-sse-proxy` (its own `key: null` defaults) under
both and allows no difference.
The `wait-for-mongodb-auth` init container must run the app's image; the render now fails if it
doesn't.

### ClickHouse resources & storage (the load-bearing path)

- `clickstack.clickhouse.cluster.spec.containerTemplate.resources`: limits `cpu 4 / memory
  8Gi`, requests `cpu 1 / memory 2Gi`. **`cluster.spec` is the ONLY path upstream clickstack
  honours** — it renders only `clickhouse.cluster.spec` into the `ClickHouseCluster` CR.
- `clickstack.clickhouse.cluster.spec.dataVolumeClaimSpec.resources.requests.storage: 15Gi`
  — the REAL data-volume size (raised from the upstream 10Gi after the retention incident).
  Helm deep-merges `cluster.spec` over the upstream default, so only the overridden key is
  set.
- The inert top-level `clickstack.clickhouse.persistence` (50Gi), `clickstack.mongodb.persistence`
  (10Gi) and `clickstack.otel` (`enabled`, resources) are deleted (0.1.65): upstream never read
  them, and clickstack 3.6.0 refuses a render that sets any of them. Storage is real at 15Gi via
  `dataVolumeClaimSpec`; the image is `cluster.spec.containerTemplate.image`.
- `clickstack.otel-collector.enabled: false` — the bundled OpAMP otel-collector subchart is
  DISABLED: it crashlooped (OpAMP supervisor mode ignoring the chart `--config`) and is
  redundant (Krateo's own collectors do the ClickHouse ingestion with
  `krateo.io/composition-id`).
- `clickstack.mongodb.spec` memory (0.1.70): the `mongod` container (merged by name into the operator's
  StatefulSet through `spec.statefulSet.spec.template.spec.containers`) has requests `memory 512Mi` and
  limits `memory 1Gi`, no cpu; `mongodb-agent` is not listed. `additionalMongodConfig` has only
  `storage.wiredTiger.engineConfig.journalCompressor: zlib`: 0.1.70-0.1.72 also stated `cacheSizeGB: 0.25`,
  removed in 0.1.73 so that an upgrade disrupts MongoDB once (a changed mongod config restarts mongod in place,
  changed resources replace the pod; together they were two disruptions). mongod's default cache under the
  1Gi limit is the same 256 MB (`max(50% of (RAM - 1 GB), 256 MB)`, RAM being the cgroup limit). Before 0.1.70, the
  operator's 500M default applied and, on a production cluster over 7 days, mongod's working set peaked at 477 MiB (average 452 MiB), at the limit.
- `clickstack.mongodb`: `enabled: true`, plus a StatefulSet PVC
  retention policy (`whenDeleted: Delete`) passed through `spec.statefulSet.spec` so MongoDB
  PVCs are reaped on teardown. The ClickHouse/Keeper orphaned-PVC reaper is **not** a chart
  hook (a composition post-delete hook doesn't run reliably under cdc uninstall) — it lives
  in the installer's ordered-teardown path (installer ≥ 0.2.191).

## `charts/otel-collector-deployment` — cluster-level collector

All under `opentelemetry-collector:` (the upstream dep):

- **Export copy (`exportCollector`, 0.3.32).** `opentelemetry-collector.config.exportCollector.endpoint` (empty by
  default; this chart's own key, removed before the collector config is built) appends exporter `otlp/export`
  (plaintext OTLP/gRPC; since 0.3.42 repeated after 1 to 5 seconds for at most 120, from a queue of 24 batches for each signal) after the ClickHouse exporter of `logs`,
  `logs/definitions` and `metrics`, so a copy goes to the export collector (`krateo-otel-export`). Empty: the render
  differs from 0.3.31's only by the image tag and the chart label. It needs an image with the `otlp` exporter, which the
  default image `1.0.11` has: the Krateo collector build up to `1.0.10` lists only the `clickhouse` and `debug` exporters,
  so the render fails on those tags with the key set. It also fails when a
  forwarded pipeline does not end in `batch`. This image counts batches, not bytes: a batch above 4 MiB is refused by the
  export and counted. While the export is away up to 26 batches for each signal stay in this pod's memory. By calculation the memory
  limiter begins to refuse, for ClickHouse too, when a batch has more than about 1 MiB on average. In a cluster that large raise the memory limit, or
  unset the endpoint while the export is away for long. The reasoning, the measurements and the namespace attribute are in the
  daemonset's section ("The export copy"); `k8s.namespace.name` is set by the receivers themselves here (k8sobjects on
  namespaced objects, k8s_cluster on pod metrics, read from their source, not run: both need an API server), and
  node-level metrics have none.

- `mode: deployment`, `replicaCount: 1`, image
  `ghcr.io/krateo-platformops/otel-collector:1.0.6` (`1.0.6` = 1.0.5 with its tests run in CI; `1.0.5` = adds `transform`; `1.0.2` =
  clickhouse-exporter schema-recreate-on-reconnect; `1.0.1` = patched k8sobjects receiver; `1.0.10` = it survives a failed list; `1.0.11` = adds the `otlp` exporter), `command.name:
  otelcol-krateo` (the binary kept its name when the image repo was renamed).
- `clusterRole.create: true` with read rules on core/apps/batch/autoscaling resources plus
  `get` on the Krateo CR groups (`composition.krateo.io`, `templates.krateo.io`,
  `widgets.templates.krateo.io`, `deployment.krateo.io`, `core.krateo.io`) — needed so
  `compositionresolver` can resolve an involvedObject to its owning composition.
- `presets` all disabled (the chart hand-rolls `config`).
- **The chart renders the collector's ConfigMap** (`templates/configmap.yaml`, 0.3.21) and
  upstream mounts it (`configMap.create: false`, `configMap.existingName`). It takes
  `config` as Helm merged it, upstream's defaults included, leaves out upstream's default
  receivers and pipelines it does not run, and builds the result with upstream's own config
  template; `checksum/config` hashes it. Override `config.*` as before.
- `config.receivers`: `k8sobjects` (watch Events), `k8sobjects/definitions` (0.3.25: pull
  CompositionDefinitions, `core.krateo.io`, every 5 minutes, all namespaces) and `k8s_cluster` (30s; from 0.3.41 the points of a container that has ended before carry
  the resource attribute `k8s.container.status.last_terminated_reason`, for example `OOMKilled`);
  upstream's default `jaeger`/`otlp`/`zipkin`/`prometheus` receivers and its `traces`
  pipeline are **left out** while they hold upstream's default value (no `null`: Helm 4 no
  longer applies a parent chart's nulls to a subchart, upstream Helm change 31979). Leaving
  out `prometheus` is load-bearing: the minimal `krateo-otel-collector` image compiles in only
  `k8sobjects`+`k8s_cluster`, and the collector type-validates every *declared* receiver —
  declaring `prometheus` crashloops the default install. A left-out receiver comes back when a
  pipeline names it (0.3.23), with upstream's default config unless you set one: all three
  wrappers leave a default receiver out only while it equals upstream's default **and** no
  pipeline names it.
- **No ports, no Service** (0.3.22): neither receiver listens, so every upstream default port
  (`ports.{otlp,otlp-http,jaeger-compact,jaeger-thrift,jaeger-grpc,zipkin}.enabled: false`) is
  closed, and `service.enabled: false`, because a ClusterIP Service with no ports is invalid.
  Ports and receivers go together: a receiver added that listens needs its port enabled (and
  `service.enabled: true` for a Service); `tests/collector-helm4-render.py` fails otherwise.
- **Prometheus→OTLP bridge (not wired, no values key):** the receiver is left out of the rendered
  config. Enabling the bridge is a three-part change: (1) a collector image built WITH
  the prometheus receiver, (2) set `config.receivers.prometheus` to the scrape config preserved
  in comments there (any value other than upstream's default is kept), (3) add `prometheus` to
  the metrics pipeline receivers.
- `config.processors`: `memory_limiter` (75% / 20% spike), `k8sattributes` (metadata + all
  pod labels), `resource` (inserts `telemetry.source: k8s-events`), `compositionresolver`
  (`cache_ttl 5m`, `negative_cache_ttl 30s`, `label_key: krateo.io/composition-id`), `batch`.
- `config.exporters.clickhouse`:
  `tcp://krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc:9000`, database
  `default`, tables `otel_logs`/`otel_traces`/`otel_metrics`, `create_schema: true`,
  **`ttl: 168h`** (7-day TTL stamped into table creation — retention incident, do not
  remove), retry-on-failure enabled.
- Pipelines: `logs` (k8sobjects → … → clickhouse), `logs/definitions` (0.3.25: k8sobjects/definitions
  → memory_limiter, `resource/definitions`, `transform/definitions`, batch → clickhouse), `metrics`
  (k8s_cluster → memory_limiter, batch → clickhouse), `traces: null`.
- **CompositionDefinition rows** (0.3.25): one `otel_logs` row per definition per pull, with
  `ResourceAttributes['telemetry.source'] = 'k8s-objects'` and `LogAttributes['k8s.resource.name'] =
  'compositiondefinitions'`. A failed Ready on a definition emits no Kubernetes Event, so the two
  `sre-krateo-definition-*` alerts read the condition from these rows. `transform/definitions` trims
  the Body to `metadata.name`, `namespace`, `generation` and `status.observedGeneration`,
  `conditions` and `scaleToZero` with only its `waitingSince` (`keep_keys`, since core-provider 2.13.193 writes it), then redacts JWTs. They sit in their own pipeline so the `k8s-events` tag
  stays on events alone: `sre-kubernetes-events-missing` would otherwise read them as events. Volume
  on a production cluster (79 definitions, 2026-11-28): 22,752 rows a day, about 1.2 KB each trimmed (4.3 KB
  untrimmed, before `managedFields`), about 27 MB a day uncompressed. **The receiver needs the resource
  at startup**: it is checked against API discovery, and a cluster without core-provider's CRD
  (`compositiondefinitions.core.krateo.io`) crash-loops the collector, the events pipeline with it,
  until the CRD is served. The ClusterRole gains `list` and `watch` on it.
- `config.processors.transform` (0.3.13): redacts JWTs on `logs`. It targets `body.string` because
  `k8sobjects` bodies are nested maps, which `replace_pattern(body, ...)` leaves untouched. A record
  is converted to a string only when the pattern matches, so clean records stay maps.
- `extraEnvs`: `CH_USERNAME`/`CH_PASSWORD` from the `otel-clickhouse-credentials` Secret.
- `resources`: limits `cpu 500m / memory 512Mi`, requests `cpu 100m / memory 256Mi`.

## `charts/otel-collector-daemonset` — node-level collector

Wraps the same upstream chart in `daemonset` mode, stock
`ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib` image (`command.name: otelcol-contrib`):

- **Priority** (0.1.44, value changed in 0.1.45): the agent runs at the PriorityClass `krateo-node-agent`
  (`priorityClass.{create,name,value}`; value **999999999**, `PreemptLowerPriority`, not the default class),
  which the chart creates with the host agent and the subchart's `priorityClassName` names. A node agent
  must land on every node: with no class, a node whose free cpu is below the agent's request left the
  pod Pending (`Insufficient cpu ... No preemption victims found`) and that node collected nothing.
  - **Eviction, accepted.** The class preempts: on a full node the scheduler evicts a lower-priority pod to
    seat the agent. Almost everything is lower: measured on the demo cluster, 447 pods ran at priority 0,
    tenant workloads included, so a priority-0 tenant pod can be evicted for the agent. The agent's CPU
    request (`opentelemetry-collector.resources.requests.cpu`, 100m) bounds how much: the scheduler evicts
    only as many pods as free that request.
  - **Ordering.** system-node-critical 2000001000 > system-cluster-critical 2000000000 > GKE `gmp-critical`
    1000000000 > `krateo-node-agent` 999999999 > ordinary pods (0). The value is one below `gmp-critical` so
    Google's managed-Prometheus agents always rank above ours (0.1.44 used 1000000000 and tied with it; do not
    pin 0.1.44). The schema accepts 1 to 999999999. Values above 1000000000 are reserved for system classes.
    Not `system-node-critical` itself: GKE restricts the system classes to namespaces with a ResourceQuota that
    allows them (kube-system).
  - **Ownership.** A PriorityClass is cluster-scoped and Helm-owned by the release that creates it (the
    `app.kubernetes.io/managed-by: Helm` label and the `meta.helm.sh/release-name` and
    `meta.helm.sh/release-namespace` annotations). Helm refuses to install or upgrade over an existing object
    whose label and annotations don't match the release ("invalid ownership metadata ... cannot be imported
    into the current release", `pkg/action/validate.go` in helm/helm; the check has no scope exception, so it
    covers cluster-scoped kinds). So a second release of this chart in daemonset mode on the same cluster, or
    a class someone else created, makes `priorityClass.create: true` fail. Then set `priorityClass.create: false`
    and point `priorityClass.name` and `opentelemetry-collector.priorityClassName` at the existing class (it
    must exist before the DaemonSet pods are created).
  - **Child mode** (`mode: deployment`) runs no node agent, creates no class, and needs
    `opentelemetry-collector.priorityClassName: ""` (the render fails otherwise). The tenant shipper, the
    Deployment-mode collectors and the audit collector are unchanged.
- **Tolerations** (0.1.56): `opentelemetry-collector.tolerations` defaults to `[{operator: Exists}]`, so the node
  agent runs on every node, a tainted one included (a provider's system pool with
  `CriticalAddonsOnly=true:NoSchedule`, control-plane nodes); without it that node sends no node metrics and no
  logs. The tenant shipper (also a DaemonSet that reads pod logs from nodes) reads the same value. To narrow it,
  set a list of your own: it replaces the default whole, and `[]` tolerates nothing. **Child mode** (`mode:
  deployment`) must set `opentelemetry-collector.tolerations: []` (keyed tolerations stay allowed): a Deployment
  that tolerates every taint is not evicted from a dead node and lands on nodes reserved for other work, so the
  render fails on a toleration with operator `Exists` and no key. The audit collector Deployment has none.
  `tests/collector-priority-render.py` checks each case.
- **Headless Service** (`service.enabled: true`, `clusterIP: None`) — a stable in-cluster
  DNS name for the node-local OTLP receiver
  (`<release>-opentelemetry-collector.<ns>.svc:4317` grpc / `:4318` http; under the
  installer the release is `otel-collector-daemonset`, which is the endpoint core-provider's
  `otel.endpoint` points at). Headless → consumes no Service-CIDR address.
- **OTLP ports only** (0.1.34): the container ports, hostPorts and Service ports are `otlp`
  (4317) and `otlp-http` (4318). Upstream's default `jaeger` and `zipkin` receivers, which no
  pipeline ran, are left out of the config by the chart's own ConfigMap template
  (`templates/configmap.yaml`, the same design as the deployment collector), and their ports
  (`jaeger-compact`, `jaeger-thrift`, `jaeger-grpc`, `zipkin`) are `enabled: false`. Ports and
  receivers go together: a receiver added that listens needs its port enabled;
  `tests/collector-helm4-render.py` fails otherwise.
- **No unused receivers** (0.1.35): upstream's default `prometheus` receiver (a self-scrape of
  the collector's own telemetry on `:8888`, named by no pipeline) is left out the same way, while
  it holds upstream's default. To scrape with it, set `config.receivers.prometheus` to your own
  scrape config and add `prometheus` to a pipeline's receivers: any value other than upstream's
  default is kept, and so is the default itself once a pipeline names it.
  `prometheus/agentgateway` is unaffected. `tests/collector-helm4-render.py`
  fails on a declared receiver that no pipeline names, in every collector chart.
- `presets`: `logsCollection` (without collector logs), `hostMetrics`,
  `kubernetesAttributes` (with `extractAllPodLabels`), `kubeletMetrics`.
- **Log checkpoints** (0.1.37, `presets.logsCollection.storeCheckpoints`): the agent saves its read
  positions in `/var/lib/otelcol` on the node (hostPath, created if absent), so a stopped and restarted
  agent resumes where it was, and a container that ran while it was down is read from its first line.
  Before, each restart dropped the lines written meanwhile. Still lost: what the agent holds in memory
  when it is killed rather than stopped, and the unread tail of a log file kubelet rotates while the
  agent is down. `tests/filelog-checkpoint-docker.py` proves the first and prints the other two.
- `securityContext` (0.1.37): root, because kubelet creates the hostPath as `root:root 0755`, with every
  capability dropped, a read-only root filesystem and no privilege escalation. `/var/lib/otelcol` is the
  only writable hostPath. **To refuse root**, set `storeCheckpoints: false` and your own
  `securityContext`; lines are lost on restart again. Through installer, both keys
  (and `podSecurityContext`) are declared from **installer 0.3.704**, under
  `componentValues.otel-collector-daemonset.opentelemetry-collector`. With an older installer a Helm write
  is refused, and a direct edit of the Installer CR **succeeds while both keys are dropped**, leaving the
  agent as root. Check the DaemonSet, not the CR: at the time of writing no cluster ran 0.3.704.
- **`auditCollector`** (0.1.38, off by default; settable through installer from 0.3.704): two copies of the agents' audit and gateway access-log
  pipelines behind `<release>-audit` (4317 gRPC, 4318 HTTP), so a collector roll, a drain or a pod
  deletion drops no record. Its config is cut out of the agents' rendered config; only the k8sattributes
  node filter is left out. It runs as a non-root user, and `replicas` is at least 2. Enabling it changes
  nothing until a sender's OTLP logs endpoint points at it: the agents keep their own audit pipelines.
  Send each record to one of the two, never both. **Still lost:** what a crashed copy holds, and what is
  refused until its endpoint is removed. Not tested: a node failure, ClickHouse being away, or a
  cluster's NetworkPolicies, which must allow the senders and the copies' way to ClickHouse.
  Memory: a limit of 1 GiB per copy, `memory.goMemLimit` and `memory.limiterCheckInterval`, see
  [audit-collector-memory](audit-collector-memory.md).
- `config.receivers`: `filelog` with a container parser + multiline recombine (a step of its own for the gateway proxy's container, 0.1.73);
  `hostmetrics`/`kubeletstats` at 60s (kubeletstats adds pod/container cpu+memory
  limit/request utilization and uptime metrics).
  From 0.1.70 `container.cpu.usage`, `k8s.pod.cpu.usage` and `k8s.node.cpu.usage`, and the utilization metrics derived from
  them, are the average over the time between two scrapes (60 s), and have no value on the first scrape after a start.
- **Rights on the kubelet** (`opentelemetry-collector.clusterRole.rules`, 0.1.78): the agent reads the kubelet with `nodes/stats` and
  `nodes/pods`. `kubeletstats` asks it for `/stats/summary` (`nodes/stats`, a rule the `kubeletMetrics` preset adds) and for `/pods`
  (`nodes/pods`), which says what type a volume is and what a pod requests and may use. Up to 0.1.77 the second rule was `nodes/proxy`. The metrics
  are the same.
  - **A list in your own values replaces the chart's list whole**, so a list set there keeps the rule it has, `nodes/proxy` included. Take it out,
    or set the chart's: `rules: [{apiGroups: [""], resources: [nodes/pods, pods], verbs: [get, list, watch]}]`. That value also works with an
    earlier version of this chart.
  - **Kubernetes before 1.33.** The kubelet knows `nodes/pods` from 1.32 (feature gate `KubeletFineGrainedAuthz`: off by default in 1.32, on from
    1.33, always on from 1.36). Without it the kubelet refuses `/pods`, and then **no metric of `kubeletstats` arrives**: nodes, pods,
    containers and volumes, and the volume alerts have nothing to read. The agent's log says `call to /pods endpoint failed`. In such a cluster switch the gate on in 1.32, or set the
    rule by value: `rules: [{apiGroups: [""], resources: [nodes/proxy, pods], verbs: [get, list, watch]}]`, until the cluster is updated.
  - `tests/kubelet-rights-render.py` (the rules of every chart) and `tests/kubelet-rights-kind.py` (the metrics on Kubernetes 1.36 and 1.32).
- **Volume metrics** (0.1.19, installer#393): `kubeletstats` adds the `volume` group, keeping
  `k8s.volume.available` and `k8s.volume.capacity` and turning the inode metrics off.
  `filter/pvc-volumes` keeps only PersistentVolumeClaims, because most pod volumes are
  configmaps, tokens and emptyDirs. Each point carries `k8s.persistentvolumeclaim.name`.
- **Percent of a claim in use** (0.1.60): `k8s.volume.used_percent`, a gauge per PersistentVolumeClaim, made on the node from
  `k8s.volume.capacity` and `k8s.volume.available` by two `metricsgeneration` processors (used = capacity minus available, then
  used over capacity times 100) and a `filter` that drops the intermediate `k8s.volume.used`, so one new series per claim is stored.
  It follows `filter/pvc-volumes`: an emptyDir, a token or a configmap has none. Resource attributes are the claim's own
  (`k8s.namespace.name`, `k8s.persistentvolumeclaim.name`); two claims of one name in two namespaces are two series.
  **What the percent means:** the share of the volume that is *not available to the workload*, as the kubelet reports it. That
  includes the blocks the file system reserves for itself, so it reads slightly higher than `df`: the safe side. A claim whose
  capacity is 0 gives no point (`tests/volume-used-percent-docker.py` runs the real collector on it). Read by the Metric
  `volume-used-percent` of krateo-observability and its alerts `sre-volume-filling` and `sre-volume-almost-full`. The processors need
  a collector image that compiles `metricsgeneration` (`tests/check-collector-components.py` fails the render otherwise). A child
  cluster has no kubelet volume metrics, so it has none of this.
- **ClickHouse disk metrics** (0.1.39): receiver `prometheus/clickhouse` scrapes ClickHouse's own
  Prometheus port (`prometheus`, 9363) and keeps `ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes`
  and `...TotalBytes`, through pipeline `metrics/clickhouse` to `otel_metrics_gauge`. The alert
  `sre-clickhouse-disk-headroom` (krateo-observability 0.1.60) reads the first. It needs no kubelet, so
  a child has it too. Only the agent on ClickHouse's node scrapes (a `spec.nodeName` selector); the
  `Disk*` rows are not used, they read `nan` in `system.asynchronous_metrics`.
- **Kyverno's queue** (`config.kyvernoQueue`, 0.1.79, off by default): receiver `prometheus/kyverno-queue` reads, every 60 seconds, port 8000 (`/metrics`) of the running pods with the label
  `app.kubernetes.io/component=background-controller` in `config.kyvernoQueue.namespace` (`kyverno`) and keeps one metric, `kyverno_updaterequest_total`: how many update requests exist. Pipeline
  `metrics/kyverno-queue` writes it to `otel_metrics_gauge`; it is not part of the copy for the export collector. The chart also renders a Role and its RoleBinding in that namespace (get, list
  and watch on pods), so the namespace must exist first. That Role is what the scrape needs when `clusterRole.rules` gives the agent no
  pods; the chart's own ClusterRole lists pods in every namespace already. Set the same namespace in krateo-observability (`defaultAlerts.kyverno.namespace`), whose alert
  `sre-kyverno-queue-long` (0.1.147) reads the metric. Kyverno offers it from version 1.19 on; its background controller's metrics must be on, for Prometheus, on port 8000 and without TLS, as its chart has them by default. A network policy around Kyverno has to let the collector reach port 8000.
- **Tenant shipper** (`tenantShipper`, 0.1.41, named from `tenantShipper.name` since 0.1.43, off by default): the
  platform's per-child log shipper. The platform installs it as a composition of this chart in
  `krateo-tenant-logs`, so the release namespace is the shipper's namespace. With `tenantShipper.enabled` the
  chart renders EXACTLY three objects, all named `<tenantShipper.name>-log-shipper`: ServiceAccount, ConfigMap
  and DaemonSet. `tenantShipper.name` is REQUIRED when the shipper is on, a DNS label of at most 48
  characters (the platform passes the composition's name, at most 39), so the objects' name is at most 60.
  There is no fallback to the release name: core-provider names a composition's Helm release
  `<composition>-<8 random characters>`, so `.Release.Name` is free to be whatever it makes, and nothing the
  chart renders depends on it (a render with the name unset fails, naming the key). The name can therefore be
  chosen before the render: the RoleBinding subject, the NetworkPolicy selector and the Secret go with it in one
  pass. Pod labels, the two a NetworkPolicy relies on: `app.kubernetes.io/name=otel-collector-tenant-shipper`
  and `app.kubernetes.io/instance=<tenantShipper.name>`; also `component=tenant-shipper`,
  `observability.krateo.io/tenant-namespace` and `observability.krateo.io/child-name`. The RoleBinding the
  platform creates in the child's host namespace has as subject the ServiceAccount
  `<tenantShipper.name>-log-shipper` in the release namespace. No Service, Secret, Role,
  ClusterRole or NetworkPolicy, no hostPort, no hostNetwork. The DaemonSet reads
  `/var/log/pods/<tenantNamespace>_*/*/*.log` on each node (`_` ends the namespace, so `tenant-a_` does not
  match `tenant-ab`), starts at the beginning of each file, and keeps its position in
  `/var/lib/otelcol-tenant/<compositionId>` on the node (one DNS-label segment, unique per composition
  incarnation, so a recreated child starts fresh). k8sattributes watches that one
  namespace and reads exactly two pod annotations, `vcluster.loft.sh/object-name` and `vcluster.loft.sh/object-namespace` (`0.1.58`; before, `vcluster.loft.sh/name` and `/namespace`, which the syncer fills only when empty, so a pod inside a child could set them and appear under another pod's name; the object-* ones it always overwrites; there is no fallback to the old ones: a pod without them is dropped, not trusted);
  the child then sees its own pod and namespace names (the host pod name is kept as `host.pod.name`), a
  pod without them is dropped, and only `k8s.pod.name`, `k8s.namespace.name`, `k8s.container.name`,
  `k8s.container.restart_count` and `host.pod.name` leave the node. The agent's own redaction applies. It
  inserts into the child's ClickHouse (native port) as `chlog-writer`
  (krateo-observability 0.1.63: INSERT on `otel_logs`, nothing else) through a persistent sending queue on
  the same directory, bounded at 100 batches; a full queue stops the reader instead of dropping. It is
  rendered by this chart and not by the subchart, whose logsCollection preset always mounts
  `/var/lib/docker/containers`, hardcodes the checkpoint directory and forces a ClusterRole.
  **Isolation is configuration, not a boundary:** the pod mounts all of `/var/log/pods` and the glob is its
  only filter. What protects it is that tenants have no RBAC in the shipper namespace, the platform's
  hostPath allowlist for that namespace, and these tests.

  **First start on a new child: expect the DaemonSet not Ready for several minutes.** Measured on a
  disposable cluster (2026-11-29, otel-collector-daemonset 0.1.43, selfservice#151): about 9 minutes from
  creation to Ready. The password Secret (`secretName`) is the host copy of the child's `chlog-writer`
  Secret, which exists only after the child's krateo-observability has created it and vcluster has synced
  it; the ExternalSecret retries until then. This is expected, not a fault. Look at the ExternalSecret's
  status first, not at the DaemonSet. In the same run the RoleBinding, NetworkPolicy and composition were
  created in one pass and the shipper's ServiceAccount, ConfigMap and DaemonSet followed 3 s later; once the
  Secret existed the DaemonSet reached 3/3 on 3 nodes, 11,415 rows reached the child's `otel_logs`, a
  planted marker arrived exactly once, and TCP 9000 from the shipper connected while a pod with a different
  instance label timed out.

  The keys, declared in `values.yaml` (empty while the shipper is off, so a tool that reads the file sees
  them); the first five are required when it is on and the render names the one that is missing:

  ```yaml
  hostAgent: {enabled: false}            # the node agent must not render beside the shipper
  global: {compositionId: <injected by core-provider>}   # required too
  tenantShipper:
    enabled: true
    name: tenant-ada-3f9a1c2b4d          # DNS label, at most 48 characters; the composition's name. Not the release name
    tenantNamespace: tenant-ada          # the child's host namespace; the glob is built from it
    childName: ada                       # DNS label, at most 40 characters; a label on the objects, names none
    endpoint: ada-clickhouse.tenant-ada.svc:9000   # no scheme, no userinfo; second label = tenantNamespace
    secretName: ada-chlog-writer         # in the shipper's namespace, key `password`
    resources: {}                        # optional; empty means 50m/128Mi requests, 250m/256Mi limits
                                         # (requests and limits, cpu and memory, as quantity strings)
  ```

  `hostAgent.enabled` (default true) is the `Chart.yaml` condition of the opentelemetry-collector
  dependency. `namespaceOverride` (optional, empty is the release namespace) moves every namespaced object of
  this chart, `<release>-local` and the audit objects included; with the node agent on it must equal
  `opentelemetry-collector.namespaceOverride` (the render fails otherwise), and a shipper whose namespace
  is `tenantNamespace` is refused. The schema is closed, has patterns that accept the empty form, and has
  no `default` and no `if/then`: core-provider turns it into a CRD, which cannot carry `if/then`, so the
  required-when-enabled rule is in the template. What the platform must create itself: a Role and
  RoleBinding in the child's host namespace (`pods` get, list, watch, for the shipper's ServiceAccount),
  an ingress rule to the child's ClickHouse on 9000, and the Secret. The shipper reads whole pod objects, so
  the child's ServiceAccount tokens must not be pod annotations (vcluster `useSecretsForSATokens`).
  `tests/tenant-shipper-render.py` (render, names at the 48-character worst case, and a 49-character release refused, schema, refusals),
  `tests/tenant-shipper-docker.py` (the rendered config in the pinned image, then against a real
  ClickHouse) and `tests/tenant-shipper-kind.py` (vcluster children on kind) check it.
- **Child mode** (0.1.39): `opentelemetry-collector.mode: deployment`, for a cluster whose baseline Pod
  Security Standard refuses the daemonset's hostPath volumes and hostPorts (a vcluster child). One
  Deployment takes OTLP and writes it to that cluster's ClickHouse; it reads no node. No new value:
  the mode is the switch. The values the installer in the child sets, also in
  `tests/fixtures/collector-child-values.yaml`:

  ```yaml
  opentelemetry-collector:
    mode: deployment
    presets:
      logsCollection: {enabled: false}
      hostMetrics: {enabled: false}
      kubeletMetrics: {enabled: false}
    clusterRole:
      rules: []      # drops nodes/pods (a child reads no kubelet); the pods, namespaces and replicasets k8sattributes reads stay
    tolerations: []  # the node agent's default (every taint) is refused in a Deployment (0.1.56)
  ```

  With `mode: deployment` and any of the three presets on, the render **fails**, naming the preset:
  they add hostPath volumes and the receivers that read the node. The template then removes
  `filelog`, `hostmetrics` and `kubeletstats`, the `logs` pipeline only filelog fed, and the
  `${env:K8S_NODE_NAME}` node selector of the two scrape jobs (a Deployment has no such variable).
  Everything the OTLP receiver feeds stays, `logs/audit` and its `clickhouse/audit` exporter
  included, which is what creates `krateo_audit`. New in this mode only: pipeline `logs/otlp-pods`,
  which writes an app's other OTLP logs to `otel_logs` (the daemonset reads them from the node's log
  files instead), with `filter/otlp-pods` dropping what `logs/audit` and `logs/gateway` already take.
  `<release>-local` selects the Deployment's pods (`component: standalone-collector`) with
  `internalTrafficPolicy: Cluster`, one replica being on one node. Container logs of a child's pods
  are not collected: only what apps send over OTLP. Not tested here: vcluster itself.
  Pair this mode with `defaultAlerts.containerLogs: false` (krateo-observability 0.1.69, default `true`) in the
  child's krateo-observability values: the default alerts that read container stdout/stderr are then not
  rendered, rather than `sre-alert-provider-stalled` firing forever (a `below` rule) or the `above` ones going
  blind. The 10 rules and why are in `docs/alerts.md`. Not in `tests/fixtures/collector-child-values.yaml`,
  which is the collector's values.
- **Credential headers** (0.1.24): `transform` drops every span, span-event and log attribute
  whose **key** names a credential header (`delete_matching_keys(attributes, "(?i)(authorization|cookie)")`:
  `http.header.Authorization`, `http.request.header.authorization`, `…cookie`, `set-cookie`,
  `proxy-authorization`), whatever the value. The JWT sweep catches only JWT-shaped values, so an
  opaque bearer token or a session cookie would otherwise reach ClickHouse; upstream kagent tools
  copy the raw Authorization header into spans when tracing is on. krateo-observability's
  `sre-credential-header-in-traces` fires if one ever gets through. Tested by
  `tests/credential-keys-docker.py` (workflow `check-credential-keys`).
- **Credentials inside URLs** (0.1.57; otel-collector-deployment `0.3.33` carries the same six statements in its `transform` and `transform/definitions`, which read Kubernetes
  events and object status, where a failed pull or webhook call quotes a URL; `tests/collector-masking-parity-render.py` keeps the two charts' statements byte-identical, and the
  deployment pod starting is what proves its image parses them): the same `transform` masks them in log bodies and attribute values and in span and
  span-event attribute values and the span status message. An HTTP client's error quotes the whole request URL, so the
  JWT sweep alone left `scheme://user:password@host` and `?access_token=...` in `otel_logs` (7 days) and `krateo_audit` (730).
  (1) Userinfo, in any scheme (`https`, `postgres`, `mongodb`, `clickhouse`, ...): the text between `://` and the last `@` before the
  first `/`, `?`, `#`, space or quote becomes `<REDACTED>`, scheme and host kept. (2) A query parameter, after `?`, `&`, `;` or a
  JSON-escaped `\u0026`, whose name is one of `access_token`, `refresh_token`, `id_token`, `token`, `api_key`, `apikey`, `api-key`,
  `client_secret`, `secret`, `password`, `passwd`, `sig`, `signature`, `X-Amz-Signature`, `X-Amz-Credential`,
  `X-Amz-Security-Token`, `X-Goog-Signature` and the sign-in parameters `code`, `session_state`, `session_code`, `id_token_hint`, `code_verifier`, `SAMLResponse`, `assertion`, `client_assertion` (case-insensitive, the whole name; the agent gateway writes the
  whole path of every request into its access log, so a browser's OIDC return `/cb?code=...&state=...` was stored in `otel_logs` until now, and **a URL's `code` value is no longer readable in logs**. `state` is masked only beside a sign-in parameter: when the same body, status message or attribute value also holds `code=` or `session_state=` after a separator (`/cb?state=...&code=...`). `/items?state=open&page=2` and `state=ok` stay as they are. In an attribute value with several `state` parameters in a row on the same side of a `code=` or `session_state=`, only the first of them is masked. `code` is the one name of the list that is an ordinary
  word, so it is masked only after `?`, `&`, `;` or `\u0026`, or as the start of the `url.query` attribute (`code=...&state=...`); a whole attribute value `code=1`, `exit code=1`, `status code=200`, `zipcode=20100`, `code_name=x` and `codec=1` are left alone. A `code=` as the start of any OTHER attribute's whole value is not masked): the name stays and the value, up to the next `&`,
  `#`, `;`, space, quote, backslash, closing bracket or comma (a trailing `.`, `!`, `?` or `:` stays), is replaced by `<REDACTED>`.
  Generic names (`key`, `id`) are not in the list, and an email address or an `image@sha256:` digest is not a URL
  userinfo. A bare user name with no password is userinfo too: `ssh://git@host` is stored as `ssh://<REDACTED>@host`, which is accepted (the
  pattern cannot tell a user name from a password without the colon, and a user name in a URL is often the secret). A map-bodied log record that matches is stored as its string form, as the JWT statement already does. A hostile
  password with a raw `/`, `?` or `#` in it is not valid URL syntax and is only partly caught. **Not retroactive:** rows stored
  before the upgrade keep what they hold; removing them is a separate, deliberate `ALTER TABLE ... UPDATE`. Tested by
  `tests/otlp-log-routing-docker.py` (the real collector into ClickHouse, the 0.1.56 statements beside it as the leak control).
  **The agent gateway's own rows lose the WHOLE query** (node agent `0.1.57`, so the tenant shipper too), because a list of names keeps missing one and the
  gateway writes the full path of every request, for every Gateway: `/cb?code=x&state=y` is stored as `/cb?<REDACTED>`, the path itself stays readable. Two
  shapes, recognised by what the row is and not by a Gateway's name. (1) The OTLP access-log record (scope `request`, or `agentgateway.access` from 1.6, with a
  `gateway` attribute): `http.path`, and a referer in `http.referer`, `http.request.header.referer` or `referer`, lose everything from the first `?`; `url.query`
  (the 1.6 key) is replaced whole by `<REDACTED>` and `url.path` stays. (2) The proxy's console line, which filelog takes in as key=value text: a line is the gateway's if it starts its message with `request gateway=` (the proxy's real form,
  `<time><TAB>info<TAB>request gateway=... http.path=...`; the status is MISSING when the visitor disconnects before the answer, which is an everyday case on a sign-in
  return, so the status is not required), or, as before, if it carries `http.path=` together with `http.status=` (or `url.query=` with `http.response.status_code=`); a JSON line is the gateway's with `"scope":"request"` and a `"gateway"` key, or by the same keys. It loses the query after `http.path=`, the value of `url.query=`, and the
  query of any key ending in `referer` or `referrer`, the rest of the line stays; a value in double quotes ends at its closing quote and an unquoted value ends at the next whitespace (a raw quote inside it is part of it), and the same keys are handled when the console writes the line as one JSON object (`"http.path":"/cb?<REDACTED>"`, `"url.query":"<REDACTED>"`). Another program's line (`GET /items?limit=20`) has none of those keys and is untouched;
  a line of another program that happens to print both `http.path=` and `http.status=` would be masked too. The generic statements above still run first. The
  gateway-audit projection and its classification only DELETE these keys (`keep_keys`, `transform/gateway-audit-classify`), the export collector receives what the
  node agent sends, and the tenant shipper runs the same `transform`, so nothing downstream reads a query. No values key.
  **The gateway's server spans** (node agent `0.1.58`) lose it as well: on a SERVER span, `http.path` (before 1.6; the key the gateway records the URL in) loses everything from the first `?`
  whether or not the span carries a `gateway` attribute, and with the `gateway` attribute `url.query` (1.6) becomes `<REDACTED>` and `url.full` and a referer lose their query; `url.path` stays. A
  client span, and another service's server span with a `url.query` and no `gateway` attribute, are untouched. NOT verified against a real gateway span (none was available when this was written): the
  keys are the access log's, which the proxy's code shares with its spans, so if a real span lacks the `gateway` attribute the 1.6 form (`url.query`) gets only the name list until a real span says
  otherwise. Tested by `tests/otlp-log-routing-docker.py` (six spans, with the 0.1.56 statements as the control). The deployment collector does not carry these
  statements: it reads Kubernetes events and objects, not the gateway's access log. A signed token (`key=eyJ...`) is also caught by the JWT rule alone, which is older.
  **Not covered, and stored as received:** a separator that is itself percent-encoded (`%26token=...`, `%3Ftoken=...`), a
  URL nested inside another URL's parameter (`?next=https%3A%2F%2Fa%2Fp%3Ftoken%3D...`). An HTML-escaped `&amp;` IS covered (the `;`
  before the name is a separator), and the tests say so. The test pins each of
  these gaps, so a later release that closes one has to change the test. The query-string statements on bodies carry a
  `where IsMatch(...)` guard (`?`, `&`, `;`, `\u0026`) that only skips the regular expression on text with no separator;
  `tests/otlp-log-routing-docker.py` checks, for every separator form and every credential name, that the guard never skips a body the
  pattern masks. **Cost, provisional:** about 0.05 to 2 microseconds of CPU per record for ordinary pod logs and about 22 microseconds
  per record when every line quotes a URL with a credential, measured once on a laptop's docker VM with large noise (runs differ by
  30 percent); run `hack/measure-url-masking-cost.sh > cost.tsv` on an idle machine for a figure to rely on.
- **Browser resources** (0.1.23, installer#405): browser spans arrive from snowplow's rum-ingest, so
  `k8sattributes` matches them by connection to snowplow's pod and stamps snowplow's `k8s.*`, pod
  labels and `service.version` on them. `transform/browser-resource`, right after it in `traces`,
  keeps only `service.name` on a `krateo-frontend` resource, which is all the frontend sets. Tested by
  `tests/browser-resource-docker.py` (workflow `check-browser-resource`).
- **Gateway metrics** (0.1.22, installer#406): `prometheus/agentgateway` scrapes the
  agentgateway pods on the agent's own node (Kubernetes pod discovery, selected by
  `gateway.networking.k8s.io/gateway-class-name=agentgateway` and `spec.nodeName`), at their
  `prometheus.io/port` and `prometheus.io/path` annotations, every 30s. agentgateway publishes
  metrics only as Prometheus: its metrics policy has no OTLP push. `service.name` is the pod's
  `app.kubernetes.io/name` (`krateo-agent-gateway`, `krateo-agent-gateway-platform`), the same as
  on the gateways' traces, and the receiver sets `k8s.namespace.name` and `k8s.pod.name` from
  discovery. The metrics include `agentgateway_requests_total` (route, status, `team` on the agent
  gateway), `agentgateway_request_duration_seconds` and `agentgateway_gen_ai_client_token_usage`,
  about 2,100 series on a production cluster. They run in their own pipeline, `metrics/agentgateway`, without
  `k8sattributes`. Tested by `tests/agentgateway-scrape-docker.py` (workflow `check-agentgateway-scrape`).
- **Gateway controller metrics** (0.1.58): a second job, `agentgateway-controller`, of the same receiver `prometheus/agentgateway` (so the same pipeline `metrics/agentgateway`) scrapes the
  control plane that hands the proxies their configuration: pod label `app.kubernetes.io/name=agentgateway` and NOT `gateway.networking.k8s.io/gateway-class-name` (the proxies carry it, the controller does not,
  so a proxy is never taken for the controller), port 9092 and path from its `prometheus.io` annotations (upstream agentgateway v1.8 chart, rendered from agentgateway-controller 0.8.27), on the agent's own node. It keeps only
  `agentgateway_xds_*`; `service.name` is `agentgateway`. The two counters the alerts read are `agentgateway_xds_warnings_total` and `agentgateway_xds_rejects_total`. Tested by `tests/agentgateway-scrape-docker.py`.
- **JSON log lines** (0.1.17, #54): `filelog` promotes a string `level` or `severity_text` to
  `SeverityText` (upper case) and `SeverityNumber`, and a 32-hex `trace_id` to `TraceId`, with a
  16-hex `span_id` to `SpanId` alongside it. `Body` stays the raw line and `LogAttributes` are unchanged.
  Non-JSON lines, and JSON lines with neither key, keep an empty `SeverityText`. Filter on
  `SeverityNumber >= 17` for errors, because `SeverityText` is the level as emitted: `PANIC` and
  `ERROR+1` are errors too. Unknown levels keep their text with `SeverityNumber` 0. camelCase
  `traceId` is plumbing's shortid and is deliberately not mapped.
- `config.processors.transform`: strips ANSI escapes from log bodies. The pod label
  `krateo.io/composition-id` is on the row as a resource attribute, under that name (`k8sattributes` writes a pod's
  labels under their own keys, see "Resource names of the platform"; the daemonset does not run `compositionresolver`).
- `config.exporters.clickhouse`: same endpoint/creds as the deployment chart;
  `create_schema: true` here is what creates `otel_traces` (the gateway has no traces
  pipeline); **`ttl: 168h`** — do not remove.
- Pipelines: `logs` (filelog), `metrics` (`hostmetrics, kubeletstats, otlp`), `traces`
  (`otlp`) — the `otlp` entries are how engine/cdc/app OTLP metrics and traces reach
  ClickHouse (#112).
- **SLO span metrics** (0.1.15, performance alerts built from span metrics): two more pipelines, added next to `traces` without
  changing it. The `otlp` receiver fans out to every pipeline that names it, so every span still
  reaches `otel_traces`.
  - `traces/slo`: `otlp` → `memory_limiter`, `filter/slo-spans` (keeps only `snowplow` SERVER
    spans and `krateo-frontend` spans with ScopeName `snowplow/rum-ingest`, then drops
    `http.route` `/refreshes` and `/telemetry/v1/traces` and, since 0.1.16, abandoned
    interactions, `krateo.interaction.abandoned == true` as a bool, and, since 0.1.60, the span named `krateo.widget.read.loop`: a stopped request loop is a guard that did its job, not a failed call; and, since 0.1.71, the span named `krateo.live.list.dropped`: a report of a dropped live list isn't counted as a failed call; both stay in `otel_traces`), `transform` (the same JWT redaction as
    `traces`), `transform/slo-resource` (keeps only the `service.name` resource attribute),
    `transform/slo-error` (sets `krateo.sli.error`) → the `span_metrics` connector.
  - `metrics/slo`: `span_metrics` → `memory_limiter`, `batch` → the existing `clickhouse`
    exporter, so the output lands in `otel_metrics_sum` / `otel_metrics_histogram` with the
    same 7-day TTL.
  - `span_metrics`: DELTA temporality, flushed every 60 s; extra dimensions `http.route`,
    `http.response.status_code`, `krateo.sli.error` and, since 0.1.53, `krateo.navigation.type` and
    `krateo.page.incomplete` (no default: absent from a row whose span lacks them; tested by
    `tests/span-metrics-dimensions-docker.py`, workflow `check-browser-resource`); built-in `span.kind` and
    `collector.instance.id` excluded (`service.name`, `span.name`, `status.code` kept); explicit
    ms buckets 25 … 10000; `aggregation_cardinality_limit: 2000`.
  - Metric names, attribute keys and how to query them: [SLO → span metrics](./SLO.md#span-metrics-the-inputs-for-performance-alerts).
  - `span_metrics`, `filter` and `transform` are compiled into `otelcol-contrib` 0.167.0 (`hack/check-collector-components.py`
    compares the rendered config with the image's `components`, in CI). The check is needed: `helm
    template` renders an unknown component without complaint and the collector only rejects
    it at startup.
- **Traces go to the tail sampler, not to ClickHouse** (0.1.20, observability#118 step 2). The
  `traces` pipeline enriches on the node (k8sattributes needs the sender's pod IP), redacts, then
  hands each trace to `otel-collector-tailsampling` through a `loadbalancing` exporter keyed on
  TraceId, DNS-resolving the sampler's headless Service. The resolver's `port` must be a string.
  `traces/slo` is untouched, so the SLIs still count every span. Both charts are pinned under the
  installer's `portal` feature, so neither exists without the other.
- **A node-local Service, `<release>-local`** (0.1.21): ClusterIP with `internalTrafficPolicy: Local`, OTLP on
  4317 and 4318. Use it when a sender can only be given a Service name, like the composition-dynamic-
  controllers, whose endpoint comes from a ConfigMap. The upstream Service is headless, which ignores
  `internalTrafficPolicy`: DNS returns every node's agent, and an agent's k8sattributes only knows its own
  node's pods. Senders that can use `status.hostIP` (snowplow) keep doing so. `localService.enabled` (default
  true) turns it off.
- Same `extraEnvs` Secret wiring and resources as the deployment chart.

### Extra OTLP log sources (`extraOtlpLogSources`, 0.1.51)

The daemonset's OTLP log pipelines each keep one class of record: `logs/audit` keeps `event.name` `audit`,
`logs/gateway` keeps the agent gateway's access log, and the gateway-audit pipelines keep their own classes.
An OTLP log from any other producer reaches no table. To write one to `otel_logs`, list its identity:

```yaml
opentelemetry-collector:
  config:
    extraOtlpLogSources:
      - serviceName: krateo-llm-relay      # resource attribute service.name
        scopeName: krateo.llm.relay        # instrumentation scope name
```

- Unset or empty (the default; no `default:` is stamped): the rendered config is byte-identical to before.
- Non-empty: one extra pipeline `logs/otlp-sources` (receiver `otlp`; processors `memory_limiter`,
  `k8sattributes`, `transform`, `filter/otlp-sources`, `batch`; exporter `clickhouse`, the same table and 7-day
  retention as `logs/gateway`). The `transform` stays because it carries the JWT redaction every log pipeline has.
- `filter/otlp-sources` drops a record unless its (`service.name`, scope name) is one of the pairs. A pair
  matches both values, so a listed service under another scope is dropped.
- No record is written twice. The filter also drops what `logs/audit` and `logs/gateway` keep (`event.name` is
  `audit`; scope `request` or `agentgateway.access` with a `gateway` attribute), whatever is listed. The listing
  therefore needs no assumption about what the producer sends: even `("x", "agentgateway.access")` cannot
  duplicate a gateway access log. The gateway-audit pipelines read only gateway candidates, which that
  condition already excludes.
- Each item needs both fields, matching `^[A-Za-z0-9][A-Za-z0-9._:/-]*$` (no quotes, so the OTTL string cannot
  be broken out of); items must be unique.
- The render fails with `krateoGateway.forwardOnly` (no logs pipeline) and in child mode (`mode: deployment`),
  where `logs/otlp-pods` already writes every OTLP log that is neither audit nor gateway.
- Test: `tests/otlp-log-routing-docker.py` (third run, `tests/fixtures/collector-otlp-sources-values.yaml`).

### Identity of pushed telemetry is the connection's (0.1.54)

Telemetry pushed to the node agent over OTLP (the `otlp` receiver) is attributed to a pod by where the connection comes from,
never by what the sender says about itself. Before 0.1.54 `k8sattributes` filled an attribute only when the resource did not
already carry it, and it looked a pod up by the resource's own `k8s.pod.ip` or `k8s.pod.uid` before the connection, so a workload
could claim another namespace, or another pod's IP and uid, and the claim stood. The export collector scopes on
`k8s.namespace.name`, so a claim could have talked telemetry into the export scope.

- **What runs** (on every pipeline fed by `otlp` alone: `logs/audit`, `logs/gateway`, `logs/otlp-sources`, `traces`, and the new
  `metrics/otlp`): `transform/identity-claim` before `k8sattributes` moves every identity key the sender set (`k8s.namespace.name`,
  `k8s.pod.name`, and each key a `k8sattributes` pod association reads from the resource: `k8s.pod.ip`, `k8s.pod.uid`) to
  `krateo.tmp.claim.<key>` and deletes a sender-set marker; `k8sattributes` resolves from the connection; `transform/identity-verify`
  right after looks at `k8s.pod.uid`, which `k8sattributes` sets when, and only when, the connection resolved to a pod (the claimed
  one is gone, and the render fails if `k8s.pod.uid` is not in `extract.metadata`).
- **Resolved:** the connection wins. The pod's own namespace, name and uid are on the resource; every claim is dropped.
- **Unresolved** (a sender the agent cannot identify: a `hostNetwork` pod, a client outside the cluster, a pod on another node):
  the claims are restored, so what ClickHouse holds for such a sender is what it held before, and the resource attribute
  **`krateo.identity.unverified` is set to the string `"true"`**. It is also set when nothing resolved and nothing was claimed.
  A pod's very first telemetry can also be unverified: if it pushes before the agent's pod informer has seen the pod (a moment
  after the pod starts), the connection resolves to nothing; such data is stored with its claim and the marker, and is not exported.
  **Unverified means: the identity on this data is whatever the sender said, or nothing.** The marker is part of the contract with
  the export collector, which never exports marked data, unconditionally. A sender cannot set or clear it: a sender-set marker is
  deleted first, and a resolved pod's data carries none.
- `error_mode` is `ignore`, on purpose: the statements are plain resource-key copies and deletes that cannot fail, and `propagate`
  would return an error to the receiver, which the client answers by sending the request again to every other pipeline fed by the
  same receiver. The verify statements fail closed instead: the marker is set first and unconditionally and removed only for a
  resolved pod, so a statement that stopped partway leaves data marked, never unmarked and unresolved.
- **`metrics` is split.** It was fed by `hostmetrics`, `kubeletstats` and `otlp`, and a processor cannot tell the source while
  `kubeletstats` legitimately sets pod identity itself. `metrics` keeps the two scrapers, untouched; `metrics/otlp` takes `otlp`
  with the same processors and exporters and the two transforms around `k8sattributes`. `logs` (filelog: the container parser
  reads identity from the file path) and the scrapers are not touched and never marked.
- **No `k8sattributes` in the pipeline** (`logs/gateway-audit` and the counter branches `logs/gateway-audit-excluded` and
  `logs/gateway-refused-hop`): there is nothing to resolve identity from, and these are the gateway's own audit and access-log facts,
  not workload telemetry. `transform/identity-strip` deletes the identity keys a sender set and sets nothing, so the data carries no
  namespace (and no marker: no claim is kept). It does not add identity there. `traces/slo` keeps only `service.name` already.
- In `traces` the verify step runs before `transform/browser-resource`, which still trims a browser span to `service.name`.
- The replicated audit collector is cut from the same config and carries the same transforms. **Child mode** has them from 0.1.73 in
  `logs/otlp-pods`, `logs/gateway`, `traces`, `metrics` and the two counter branches; `metrics` keeps its name there, because OTLP is its
  only receiver. A program that forwards the telemetry of others is the connection the collector sees: its rows carry the forwarder's
  namespace and pod, on the node agent and in child mode. Forward-only does not get the transforms.
- **What changes in ClickHouse for senders that were honest:** nothing, except that a `k8s.pod.ip` claimed by a sender whose pod
  resolved is no longer kept (`k8sattributes` does not set it, and the claim cannot be told from a forged one). Namespace, pod name
  and uid are the pod's own, which an honest claim already equalled. Measured on kind against the base revision:
  `tests/export-identity-kind.py`. Unresolved senders are stored as before plus the marker.
- Tests: `tests/export-senders-render.py` (where the transforms sit, the render guard, the intended diff against the base),
  `tests/export-senders-routing-docker.py` (claims restored and marked for an unresolved sender, deleted on the pipelines without
  `k8sattributes`, never on filelog or scrapes) and `tests/export-identity-kind.py` (a real cluster, workflow `check-export`).

### Time and scope of pushed log rows (0.1.73)

- **Time:** a log record sent over OTLP whose time is more than five minutes ahead of the collector's clock is stored with the time of
  arrival. This holds for the gateway's access log, the sources of `config.extraOtlpLogSources` and, in child mode, `logs/otlp-pods`; both
  time fields of the record are treated the same way. A time in the past stays as sent.
- **Scope:** in child mode a record without an instrumentation scope is stored with the scope `otlp`, so `ScopeName != ''` means "sent over
  OTLP" there too.

Tests: `tests/pushed-logs-docker.py` and `tests/collector-child-pss-kind.py`.

### The platform's names on pushed metrics, and two counters (0.1.73)

`krateo.tenant`, `krateo.org` and `krateo.blueprint` are set by the platform, in the host's gateway collector. The node agent counts metrics sent to it
over OTLP that carry one of these three resource attributes. `opentelemetry-collector.config.platformNamesOnPushedMetrics` decides what else happens:

- `count` (default): the names are stored as sent, and the counter says `would_remove`.
- `remove`: the names are deleted before the metric is stored, and the counter says `removed`.

**Switch to `remove` in a second step**, when the counter names no program that needs them. Such a program sends its metrics to
the gateway collector. Child mode only counts, whatever the setting says.

This lists every sender since the upgrade:

```sql
SELECT Attributes['name'] AS name, Attributes['action'] AS action, Attributes['sender_namespace'] AS namespace, Attributes['sender_pod'] AS pod, sum(Value) AS metrics
FROM otel_metrics_sum WHERE MetricName = 'krateo.collector.intake.platform_name' GROUP BY name, action, namespace, pod ORDER BY metrics DESC
```

Both counters are delta sums in `otel_metrics_sum`, with the service name `otel-collector-daemonset`. Add the values up. They are not forwarded to the export collector.

| Metric | Attributes | Counts |
|---|---|---|
| `krateo.collector.intake.platform_name` | `name` (one of the three), `action`, `sender_namespace`, `sender_pod` | each metric of a request whose resource has the name; the counter has no value of a name |
| `krateo.collector.intake.checked` | `kind` (`gateway`), `result` | each record of the gateway's access log |

- The sender is the pod the connection comes from, never what the data says. `unknown` and `sender unknown` mean that the collector knows no pod for the connection.
- `result` is `ok` when the pod's namespace is in `opentelemetry-collector.config.gatewayLogNamespaces` and `other namespace` when it is not. While the list is empty (the default) it is `no list set`.
- **The list only counts.** No record is refused, and what is stored doesn't change. With `auditCollector.enabled` the audit collector counts the records it receives.
- In child mode both counters are written to the child's own store.

Tests: `tests/platform-names-docker.py`, `tests/intake-counts-docker.py`.

### Paths in transform statements (0.1.73)

The chart renders every path of a transform statement with the context of its group: `set(attributes["a"], "x")` in a group with `context: log` becomes
`set(log.attributes["a"], "x")`. The meaning is the same, and the collector has nothing to rewrite when it starts. Statements you add in values can be written either way.
`conditions` stay as you write them; write their paths without the group's own context. `otel-collector-deployment` renders the statements as they are written: its image reads only the form without the context.

### Which namespaces may send to the collectors (`networkPolicy`, 0.1.73)

Off by default. With `networkPolicy.enabled: true` the chart adds a NetworkPolicy for the node agent, and one for the audit collector when that is on. Ports 4317
and 4318 then take connections only from pods in the collectors' own namespace and in `networkPolicy.namespaces`:

```yaml
networkPolicy:
  enabled: true
  namespaces: [my-apps, my-gateways]
```

- **A program whose namespace is not in the list cannot deliver to this collector, audit records included.** List the namespaces first, then switch the rule on.
- **Test it with your network plugin.** Many senders connect to their node's address (`status.hostIP`), not to a Service. Whether a policy applies on that way,
  and which sender it sees, depends on the plugin. Try one sender from a listed namespace and one from another, by the way your programs use.
- **The address of another node.** Under Cilium 1.20 (its own replacement of kube-proxy, tunnel routing) a listed sender too got no answer at another node's address. Its own node's address, the collectors'
  pod addresses and the Services stayed open. A program has to dial its own node (`status.hostIP`) or a Service, never the fixed address of one node.
- **Programs on the node's own network** (`hostNetwork`) have no pod address, and the rule does not hold them back reliably. Under the same Cilium one in a namespace that is not listed still
  reached the collector of its own node, by the node's address, the pod's address and the Service; the collectors of other nodes were closed to it. So this rule is no
  protection against programs with `hostNetwork`: limit who may start such pods.
- Only incoming connections are limited. Policies for the same pods add up: another one that admits a sender still admits it.
- The render refuses this setting together with `opentelemetry-collector.networkPolicy.enabled` or with the tenant shipper.

Tests: `tests/otlp-network-policy-render.py` and `tests/otlp-network-policy-kind.py`.

### Resource names of the platform are set by the collector (0.1.72)

The names the platform sets or reads itself (`telemetry.source`, `k8s.*`, `krateo.<name>`, `service.*`, `container.*`) have a dot and no slash.
`k8sattributes` stores what a pod says about itself under other names:

- **Pod labels:** a key with a slash (`app.kubernetes.io/name`, `helm.sh/chart`, `krateo.io/composition-id`) or without a dot (`app`) is stored
  under its own key. **A label whose key has a dot and no slash (`team.name`) is not stored.** To store one, add a rule for it under
  `config.processors.k8sattributes.extract.labels`; that list replaces the default one, so repeat the default rule
  (`tag_name: $$1`, `key_regex: (.*)`, `from: pod`), which the chart then narrows as above.
- **Pod annotations `resource.opentelemetry.io/<name>`:** `service.name`, `service.version`, `service.namespace`, `service.instance.id`,
  `deployment.environment` and `deployment.environment.name` are stored under `<name>`; `service.name` decides the row's `ServiceName`.
  Others are not stored.
- **Pushed telemetry:** `telemetry.source` is deleted from what a sender sends to the node agent. `otel-collector-deployment` sets it on the
  events and objects it reads.

This holds in every mode (node agent, audit collector, child mode; the deletion on pushed telemetry holds where the identity transforms run, see above).
Tests: `tests/resource-names-kind.py` (workflow `check-export`) and `tests/export-senders-render.py`.

### Security logs in a table of their own (`securityLogs`, 0.1.76, off by default)

The gateway's access log and the logs of listed containers can also be written to `krateo_security.krateo_security_logs`, with permitted fields only and with their own
login and queue: `opentelemetry-collector.config.securityLogs`. Values, fields and behaviour: [security-log-table](security-log-table.md#the-collector-otel-collector-daemonset-0176).

### Texts that are not stored with the pod logs (`scriptOutput`, 0.1.72)

The output of check and repair scripts is not stored with the pod logs. incident-provider runs every script in a pod of one namespace; a row of a pod there keeps its time, pod, container and stream, and its text is `text not stored`. The severity, the trace ids and every other log attribute are empty. Who needs the output reads it in the incident, with the rights that apply there.

- `opentelemetry-collector.config.scriptOutput.namespaces` (default `[krateo-incident-checks]`) must name incident-provider's `checks.namespace`. Set both from one place. The render refuses an empty list, a name that isn't a namespace, `krateo-system`, `kube-*` and the release's own namespace.
- A pod with exactly the name of a script pod in another namespace stores no text either. It reads `text not stored, namespace not configured`, and `sre-check-scripts-namespace-differs` fires (krateo-observability 0.1.138).
- These rows carry the log attribute `krateo.not_stored`, with the value `script` or `namespace not configured` (and `not a JSON line` for the containers below). Only the collector sets it: a record that arrives with it loses it.
- The pods of a virtual cluster are recognised by the name vcluster gives them on this cluster. That name is cut at 63 characters, so the beginning of the namespace is enough; the tenant shipper reads vcluster's annotations and compares the whole name.
- `scriptOutput.enabled: false` stores the output again.

Three more texts are left out, by the message of the line, compared whole:

| Line | Left out | Stays |
|---|---|---|
| an assistant's `Tool execution started`, `Tool execution failed`, `Tool execution completed with error` | the values of `args`, `error`, `errorVerbose` | tool, call id, session id, `argKeys`, `reason`, `durationMs` |
| an assistant's `Found memories`, `Searching memory`, `Failed to parse summary as JSON, using original content` | the values of `query`, `output`, `error` | everything else |
| incident-provider's line and event with the reason `ChecksUnknown` | the output quoted after the exit code | script, runs, exit code, `reason` |

**Containers that write only JSON lines** (`opentelemetry-collector.config.jsonOnlyContainers`, default `[kagent]`, 0.1.73). `kagent` is the container of the assistants' runtime, whose lines all begin with `{"level":"`.

- The file reader passes a line above 100 KiB on in parts, and only the first part has the message the table above goes by. In these containers a row that does not begin with `{"level":"` reads `text not stored, not a JSON line`, without severity and trace ids. The row stays, so you can see how many there are.
- **The alerts still see such a row.** When the line contains a phrase that `sre-app-panic`, `sre-app-out-of-memory`, `sre-upstream-timeouts`, `sre-rbac-denied-burst` or `sre-certificate-expiry-warning` looks for, the row names it: `text not stored, not a JSON line; it contains "panic: "`. Several stand with a comma between them. The phrases are a fixed list in the chart; nothing else of the line is stored.
- Everything after the first line break of a row reads `(text not stored)`. The runtime's own lines have no line break.
- **A line that begins with two spaces or `}`** is joined to the JSON line before it, as in every container. It counts as text after a line break: it is not stored, and no phrase in it is named.
- **A crash report is not a JSON line**, so it is not stored. Read it with `kubectl logs --previous` while the pod is there.
- **If you build your own assistant:** an assistant's image should write its log as JSON lines; the text of other lines is not stored. To read them, use `kubectl logs`.
- `kagent` is the name of the main container of **every** assistant, also of one with its own image. Taking it out of the list, or setting `[]`, switches the rule off for all of them.
- **Before you add a container:** in a container of this list, the alerts `sre-krateo-composition-reconcile-error` and `sre-audit-queue-not-sent` don't see a line that is not JSON. Do not add a Krateo controller or a program that writes audit records unless all its lines are JSON.
- The list takes container names in every namespace. The render refuses `agentgateway`, which writes text lines and has the rules described under the gateway proxy.

**The error texts of ClickHouse** (`opentelemetry-collector.config.scriptOutput.clickhouseErrorContainers`, default `[]`, off; otel-collector-daemonset 0.1.78 or later). Of an error of ClickHouse the code is stored, and not its text. It works with `scriptOutput.enabled: false` too. Set the list to `[clickhouse-server]`, the container of the operator's ClickHouse, and both are left out.

- A row of level `Error`, `Critical` or `Fatal` keeps time, thread, query id, level, the part of the server and, when it stands right behind, the code and class of the error: `... <Error> executeQuery: Code: 6. DB::Exception: (text not stored)`. Everything else of it is left out, whatever it is, in a crash report the changed settings too. What a code means: `SELECT errorCodeToName(6)`.
- A row of another level keeps its text, up to the text of an error, a statement in brackets (`(query: `, `(in query: `) or a line break.
- Of such a row no phrase is named. The alerts that look for `Connection refused` or `Permission denied` leave out the chart's own ClickHouse (service `krateo-clickstack-clickhouse-clickhouse`) anyway; for a ClickHouse with another release name, or a tenant's own, they no longer count its errors once its container is on the list.
- A row that does not begin as a line of ClickHouse's own log reads `text not stored, not a line of ClickHouse's log` and carries `krateo.not_stored`. That is so for the lines of a stack trace.
- The whole text stays in the pod's log on the node (`kubectl logs`) and in ClickHouse's own tables, `system.query_log` for three days; how to set their expiry: [Scope of the record](security-log-table.md#scope-of-the-record).
- Keep the text log at level `information`, which krateo-observability sets. With `jsonLogs` of the operator every row is left out.

Rows stored before the upgrade stay as they are.

### Visitors' addresses are shortened (`addressMinimisation`, 0.1.59)

A visitor's address is personal data. Since 0.1.59 the node agent and the tenant shipper write a PUBLIC address as the network it belongs to, in two places, by two rules (`opentelemetry-collector.config.addressMinimisation`, default ON).

- **The gateway's ordinary logs** (`enabled`; processor `transform/address-minimise-log`, right after `transform` in `logs` and `logs/gateway`, and in the tenant shipper): `client.address`, `src.addr`, `raw_peer_address`, `verified_client_address` and every entry of `source_xff`, and in free text (a console line, the proxy's own error lines such as `failed to terminate TLS ... src.addr=<address>:<port>`) the value after `src.addr=`, `"src.addr":"` and the same for `client.address`. A public IPv4 address becomes `203.0.113.0/24`, a public IPv6 address `2001:db8:1::/48`, the port and the brackets are dropped. An internal address stays whole (`internalRanges`: 10/8, 172.16/12, 192.168/16, 100.64/10, 127/8, 169.254/16, ::1, fc00::/7, fe80::/10), an IPv4-mapped IPv6 address counts as IPv4. `verified_client_network` passes; `unverified_client_network` is used nowhere.
- **The audit records of every writer** (`audit.enabled`; processor `transform/address-minimise-audit`, after the projection and right before `batch` in `logs/audit` and `logs/gateway-audit`, one definition for both, so the export copy gets the already shortened record; a test fails if another processor is put between it and `batch`): the EXACT address (`krateo.request.client_address` and the `krateo.request.source_ips` entries as they are) stays under three conditions only, read on the projected record: (1) `krateo.audit.outcome` is `denied` (the older field `outcome` is not read); (2) `krateo.action` is in `audit.exactAddress.actions`, by exact name, no prefix matching, so a new action errs on the side of less data (default: `authn.login.basic`, `.ldap`, `.oidc`, `.oauth`, `.serviceaccount`, `authn.stepup.oidc`, `pam.request`, `pam.stream`, `pam.replay`, `pam.replay.list`, `membership.join`, `membership.leave`, `grant.exchange`, and an identity provider's own events `idp.signin`, `idp.signout`, `idp.account.credential_set`, `.credential_removed`, `.reset_requested`, `.email_changed`, `.email_verified`, `.profile_changed`, `.setup_link_used`, `.created`, `.provider_linked`, `.provider_unlinked`, `.impersonated` (from 0.1.76), `idp.admin.create`, `.update`, `.delete`, `.action`, and `authn.delegate`, `token.exchange`, `authn.session.end`, `authn.session.unblock`, `authn.username.reserve`, `authn.username.release`, `group.create`, `group.describe`, `group.delete`, and from 0.1.75 `authn.username.retire`, `authn.username.move`, `user.deactivate`, `user.reactivate`, `user.deletion_request`, `user.deletion_withdraw`; a list set in values replaces the default whole); (3) an entry of `audit.exactAddress.resources` matches (`{group, resource, subresource (optional), namespace (optional), verbs}`, compared with `krateo.audit.object_ref.api_group`, `.resource`, `.subresource`, `k8s.namespace.name` and `krateo.audit.verb`; a `namespace` is an exact name (a wildcard fails the render), missing means any namespace, and a record without a namespace never matches an entry that names one, which is how a ConfigMap an administrator writes in two namespaces is told from a customer's ConfigMap elsewhere; group `""` is the core group and matches a record whose group is missing or empty; an entry without a subresource matches only records without one; `krateo.audit.dry_run: true` never counts; an entry without verbs, or with a wildcard, fails the render; empty by default, the installer sets entries). Every other record loses `krateo.request.client_address` (removed, not shortened), and the public entries of `source_ips` become a network, internal ones whole. A refusal is often written as a second record beside an intent: the intent has no `outcome=denied` and loses the address, the result keeps it, as intended. For the gateway's own record the last `source_ips` entry is the real TCP peer: `raw_peer_address` when the access-log line has it (the gateway behind PROXY protocol), else `src.addr`. From 0.1.77 `krateo.request.claimed_addresses`, the addresses named by a request's headers, is handled like `source_ips`: exact under the same three conditions, else each public entry a network. A record holds at most 32 entries; of more than 8 the first 8 and the last stay, and one `::/0` stands for the others. The last entry of this list is not the TCP peer. Anything else in place of the list, a text for example, becomes one `::/0`. Update the collectors before a program that writes the field: an earlier version stores it as it came. Before going back to a version before 0.1.77, set the senders of `krateo.request.claimed_addresses` back first.

- **Audit keys that are deleted from log records that are not audit records.** A log record whose `event.name` is not `audit` loses a fixed list of audit keys, and from 0.1.75 also those for an account at the identity provider (`affected_user.claim`, `identity.claim`, `moved_to.claim`, `reserved_for.claim`, `lookup.identity_claim`) and for the object a membership comes from (`membership.origin_ref.namespace`, `membership.origin_ref.name`), and from 0.1.76 the identity provider's keys for the administrator in a session (`identity_provider.impersonator.id`, `.name`, `.realm`), the groups of an account (`identity_provider.groups_at_reading`; the count stays) and the id of a group (`identity_provider.group_id`), and from 0.1.77 `krateo.request.claimed_addresses`. Each key is matched by its whole name. This has no switch.

- **Traces** (`traces.enabled`; processor `transform/address-minimise-trace`, right after `transform` in the `traces` pipeline): the tracing library sets `client.address` on every server span from the FIRST `X-Forwarded-For` value, so once the gateway sets that header every tenant action would stand in `otel_traces` with an exact address. The keys in `traces.keys` (`client.address`, `network.peer.address`, `source.address`, `http.client_ip`, `net.peer.ip`, `net.sock.peer.addr`, `src.addr`, `source_xff`) are shortened on span, resource and span event attributes, with NO exact exception: exact addresses exist only in the audit trail. On a span only when its kind is SERVER or CONSUMER or it carries a `gateway` attribute; a CLIENT span's peer keys name the server it called and stay. `span_metrics` uses none of these keys as a dimension. The tail sampler's OTLP receiver is fed by the node agents' `loadbalancing` exporter only, by design, so spans reach it already shortened; a sender that pushed to it directly would bypass the shortening.

A component that writes `krateo.request.client_address` may take the visitor's address from the gateway only once 0.1.59 runs on every node and in every tenant: before that, ordinary actions are stored with the exact address.

An address that cannot be shortened with certainty (a broken value, `unknown`, an empty string, an IPv4 tail after IPv6 groups, a mapped address written in hex, `1::2:3:4:5:6:7`, whose first three groups are not `1:0:0`) is replaced as a whole by `0.0.0.0/0` (IPv4-looking) or `::/0`: an address was here that could not be shortened with certainty. OTTL cannot parse an address, so the statements are generated (templates/_address-minimise.tpl): the result starts as the placeholder and is overwritten only by a statement that recognised the shape, the original is deleted afterwards, so a statement that fails (error_mode `ignore`) can only leave the placeholder. Lists are unrolled to 8 entries; with more, one placeholder stands for the middle ones and the last entry is kept and shortened on its own.

Limits, on purpose: `ipv4Prefix` is 8, 16 or 24 and `ipv6Prefix` 16, 32, 48 or 64 (the cut is on an octet or group boundary; another value fails the render). In an attribute field every CIDR of `internalRanges` is honoured (IsInCIDR); in free text only what a regular expression can say (any IPv4 range, `::1/128`, IPv6 ranges of 16 bits or fewer whose first group has four hex digits), and another range is simply shortened there too, which is the safe side. An internal address in an attribute field loses its port. The node agent (`mode: daemonset`) and a child cluster's collector (`mode: deployment`) run the same processors, and the tenant shipper the ordinary-log one; a test fails if a pipeline of either mode that writes logs or traces to a store lacks the one that fits it. The rules are statement groups with a condition the collector checks once per record, so a line without an address costs a few checks (the attribute fields set, `source_xff` set, the body holding the lower-case text `src.addr` or `client.address`: the proxy writes its keys in lower case, and a key spelled in capitals is not found); in free text a port follows an IPv6 address only inside brackets; the keys that name an address in free text are a value (`textKeys`, default `src.addr` and `client.address`, forms `key=address`, `key="address"`, `"key":"address"`; letters, digits, dot, underscore and hyphen only, matched at a boundary, so `myipAddress=` is not `ipAddress=`), one more text search per line for each key; a line that DOES carry an address costs more: measured about 130 microseconds per line (CPU 9.3 s to 34.7 s for 200,000 lines each with an address in the body and in `client.address`, one OVH `small` machine, 2026-12-22), against about 1.5 microseconds for a line without one, so a very busy gateway that logs an address on every line, or a flood of bad connections, pays that rate; a line of one program logged inside the JSON string of another (`\"src.addr\":\"203.0.113.9\"`, a backslash before each quote) is handled too; `tests/address-shortening-cost-docker.py` prints the measured cost on 200,000 lines without an address, in CI.

The gateway's access-log row (0.1.68) is bounded in two ways. The labels of the excluded-hop counter `krateo.gateway_audit.excluded` (`mcp.method.name`, `a2a.method`, `http.method`) come from fixed lists, taken from the protocol specifications named in `values.yaml` next to the processor `transform/gateway-excluded-labels`; any other value is written as `other`, an empty one stays empty, and the row in `otel_logs` keeps its text. Every text of the row named here has a length limit: `tool`, `mcp.method.name`, `gen_ai.tool.name` and `gen_ai.prompt.name` 128 bytes, `gen_ai.request.model` and `agw.ai.original_model` 256, `error` 1024, `mcp.resource.uri` 1024 after its query is removed, each cut with `...TRUNCATED`; the HTTP method (`http.method`, `http.request.method`, `http.request.method_original`, and the method the record's title begins with) 32 characters, with the same mark (0.1.73); `a2a.method`, `a2a.result.kind` and `a2a.context.id` 64 characters with the mark (0.1.73); `a2a.task.state` is one of the protocol's states or `other`; the gateway's spans have the same limits on these fields and on the method in the span's name, and a span's name has at most 256 characters (0.1.73); a value that ends with the mark and has at most 4 x limit + 12 bytes (what a cut by characters gives) is left as it is; `mcp.session.id` is replaced by `sha256:` and the first 16 hex characters of its SHA-256 (a value of exactly that form is left). The limits are in one block of the shared log `transform` in `values.yaml`. The error text of the row is masked, then cut: the credential and URL masks run over it, the detail of a parse error (a text with `failed to parse` or `response body failed`: everything after the first `:` that follows) is replaced by `(detail withheld)`, and the cut to 1024 comes last. The `error` field of the console line is treated the same way, its cut counted in characters. The stored console line of the gateway (text or JSON) is cut at 16384 bytes with the same mark, by the last block of the shared log `transform`, so every masking has run on the whole line first; a shorter line is not touched.

The gateway's console line (text and JSON format) carries the forwarded chain as `source_xff`: one address, a list, an address with a port. From 0.1.68 the value is replaced whole by `<REDACTED>` in the console line (empty stays empty); the exported record keeps the chain, shortened as above. The chart never applies `source_xff` as a text key, whatever the list holds; an entry for it does no harm. `src.addr`, `client.address` and `raw_peer_address` (the TCP peer the gateway writes when the PROXY protocol is on) are always applied, and a values file that sets `textKeys` replaces the default list, so it only adds keys.

The gateway proxy's warnings about unreadable answers are stored without the answer's text (0.1.71). This holds for every agentgateway proxy: the rule goes by the container name `agentgateway`, which the controller gives each proxy, in text and in JSON format. Time, level, module and message stay, so an alert on the message still works, and an error of another kind (`upstream call timeout`) stays.

- The fields `body` and `error_body` are removed. A text line writes them without quotes, so everything from the field to the end of the line goes, also a field behind it.
- `error` reads `(detail withheld)` beside such a field and in a line that says `failed to parse`, `failed to deserialize`, `failed to marshal` or `failed to decode`.
- In a message, in the request line's `error` and in the exported record's `error`, the text after such a sentence and its `:`, after `, body=`, and after a decoder's `invalid type:`, `invalid value:`, `unknown variant` or `unknown field` reads `(detail withheld)`; what stands before it stays, and a text that was withheld before it was written is stored as it is.
- Any other error text is stored, with the masks for credentials, tokens and sign-in parameters applied to it as to every line. A provider's free text that has none of these beginnings is therefore still readable.
- A text with several lines arrives as several log lines. In that container a stdout line that does not begin with the proxy's time (six digits of a second) and level, each followed by a tab (or `{"level":...,"time":...`), belongs to the line before it: the file reader joins them, and the row keeps its first line and one `(detail withheld)` for everything after it (0.1.73). So such a text is one row, however many lines it has, and the row does not say how many there were. A text above 128 KiB becomes a few rows. This also holds for any other message with several lines.
- stderr isn't changed. A crash report of the proxy (a Rust panic) goes there and is stored whole; its message can hold a value the program was working on.

Every line of the proxy's container is masked and cut, whatever fields it has (0.1.72). The collector goes by the container's name, which it takes from the path of the log file.

- `http.path` and a referer are stored without their query, `url.query` and `mcp.session.id` read `<REDACTED>`, in text and in JSON. The exported record of the same request keeps the session's handle (`sha256:` and 16 hex characters): search by it there.
- On stdout everything after the first line break of a row reads `(detail withheld)`.
- A row that is withheld has no severity, and the severity text is one of the proxy's five levels or empty.
- Every line is cut at 16384 bytes with the mark `...TRUNCATED`, not only a request line.
- For what a request did, read the exported record; the console line is for a person looking into the proxy.

Rows stored before the upgrade stay as they are.

**Before you upgrade:** the default changes. After this release a query or a HyperDX view that reads a visitor's full address from `otel_logs` (`src.addr`, `client.address`, `source_xff`) gets a network, and `krateo_audit` has no `krateo.request.client_address` outside the kinds above. A search of this repository, nightly-review, clickstack-agent, incident-agent, clickhouse-mcp-server, alert-provider and the frontend found no reader of these fields; a saved HyperDX search made by hand is not in any repository. The way back is `opentelemetry-collector.config.addressMinimisation.enabled: false` (ordinary logs) and `...audit.enabled: false` (audit records); the node agent rolls once on either change. Rows already written are not rewritten.

### The export copy (`exportCollector`, 0.1.54)

An optional copy of what the node agent writes to ClickHouse, sent to an in-cluster **export collector** (chart
`otel-collector-export`, Service `krateo-otel-export`), which alone holds the outbound endpoints, their credentials
and the rule for which namespaces' telemetry may leave. Off by default. The three sender charts have the same key:
`otel-collector-daemonset` (this section), `otel-collector-deployment` and `otel-collector-tailsampling` (their
sections below).

```yaml
opentelemetry-collector:
  config:
    exportCollector:
      endpoint: krateo-otel-export.krateo-system.svc:4317      # host:port, no scheme. Empty (the default) = off
      auditEndpoint: krateo-otel-export.krateo-system.svc:4319 # empty (the default) = audit records are not forwarded
      queueBytes: 4194304                                      # the queue of the copies in memory, for each signal (0.1.74)
```

- This chart's own key, like `krateoGateway`: `templates/_collector-config.tpl` reads it and removes it before the
  collector config is built. Both empty (the default): the export adds nothing, and the render is the same as with the key
  absent. Against 0.1.52 the node agent's render differs only by the pushed-identity change above (`tests/export-senders-render.py`
  compares the default, child, gateway-forwarding, forward-only, extra-sources, audit-collector and tenant-shipper renders with the
  branch point's, with that change undone; forward-only and the tenant shipper are byte for byte the branch point's).
- The exporter's TYPE name follows the image: the daemonset and the tail sampler run the contrib 0.167.0 image, which lists the gRPC OTLP
  exporter as `otlp_grpc` (`otlp` is a deprecated alias there that the components gate does not match), so their exporters are
  `otlp_grpc/export` and `otlp_grpc/export-audit`; the deployment chart's Krateo collector calls it `otlp`, so it keeps `otlp/export`.
  Nothing that existed before (`otlp/gateway`, the loadbalancing exporter's own protocol, the receivers) is renamed.
- With `endpoint` set, exporter `otlp_grpc/export` (OTLP/gRPC, plaintext: the hop is inside the cluster) is appended,
  after the ClickHouse exporter, to the pipelines that write a table: `logs`, `logs/gateway`, `logs/otlp-sources`
  (when `extraOtlpLogSources` makes it), `metrics`, `metrics/otlp`, `metrics/slo`, `metrics/agentgateway`, `metrics/clickhouse` and
  the two counter pipelines `metrics/gateway-audit-excluded` and `metrics/gateway-refused-hop`. Not `traces`: spans
  leave the agent for the tail sampler, which forwards what it keeps. Not `metrics/gateway` (a child's forward to the
  host gateway).
- With `auditEndpoint` also set, exporter `otlp_grpc/export-audit` is appended to `logs/audit` and `logs/gateway-audit` and
  to nothing else, so audit records reach the export collector on a port of their own and never through the logs
  port. `auditEndpoint` without `endpoint` fails the render.
- **The replicated audit collector** (`auditCollector.enabled`) is cut out of this same rendered config, so it
  forwards the same way, `auditEndpoint` included. This is deliberate: once a sender's OTLP logs endpoint points at
  `<release>-audit`, its records no longer pass through the node agent, and a copy forwarded by the agent alone would
  lose them. A record goes through one of the two, never both.
- **The render fails** with `krateoGateway.forwardOnly` (a forward-only collector writes to no ClickHouse and carries
  one sandbox run's metrics), in child mode (`mode: deployment`: a child cluster's telemetry belongs to that child and
  does not leave through the host's export path), with `tenantShipper.enabled` (the shipper carries one child's logs),
  in any mode but `daemonset`, with `auditEndpoint` and no `endpoint`, and when a pipeline that would gain the exporter
  does not end its processors in `batch` (below). A malformed endpoint (a scheme, no port) fails the schema.
- **Copies for the export are repeated briefly (0.1.74).** While the export's pod is replaced nobody listens for some seconds. A copy that could not be
  handed over is sent again after 1 second, then at growing intervals of at most 5 seconds, for at most 120 seconds (`retry_on_failure`; one try has 5
  seconds). Meanwhile it waits in a queue in memory, one for each signal and exporter, of `exportCollector.queueBytes` (default 4194304, 4 MiB; 4 to 8 MiB
  are allowed). A copy that finds the queue full is refused and counted, and so is one that was given up. What still waits when the export is back is sent. What still waits when the
  collector itself is stopped is tried once; what fails then is not delivered, and no
  counter that reaches the store says so.
  - **How long the queue lasts** is its size divided by what the collector sends in that signal: 4 MiB are about 50 seconds at 80 kB/s and 7 minutes
    at 10 kB/s. The connection comes back later than the export: gRPC waits longer after each failed
    dial, about 20 seconds after a short interruption and up to two minutes after a long one. Read your rate from `otelcol_exporter_queue_size`, which is
    in bytes for these exporters, while the export is away.
  - **Memory.** `hack/check-queue-budget.py` adds the queues up for ClickHouse and the export both away and every queue full: 400 of the node agent's 512
    MiB with 4 MiB for each queue, 448 MiB with 8 MiB. That is above `GOMEMLIMIT` (409 MiB), so with 8 MiB raise the memory limit too. In that case the
    copies also take room that the ClickHouse queues could use before the memory limiter refuses: about 41 MiB are left for them instead of 61.
    For the tail sampler about 54 MiB are left instead of 61; for the audit collector nothing changes. With a wrong address the queues stay full, and
    the smaller share stays until the address is corrected.
    These figures are calculated.
  - **Requests have at most 3 MiB**; the export takes 4 MiB. A batch between 3 MiB and the queue's size is cut; one above the queue's size (200 records
    of more than 21 kB on average) is refused whole and counted. A single record above 3 MiB is left out of the copy, and the collector
    says so only in its log (`Failed to split request.`), in no counter.
  - **A batch step of their own.** A queue counted in bytes refuses a batch that is larger than itself, so the copies are batched in small portions
    (`batch/export`: 200 records, or 5 seconds) in the pipeline that carries them. Three metric pipelines that end in `batch` (`metrics/slo` and the
    two gateway counts) hand their batches over directly.
  - **The chart's names.** While an endpoint is set, a `batch/export` processor or an `otlp_grpc/export` exporter of your own is overwritten without a
    message, and a pipeline of yours that names `batch/export` gets the batches of 200 records.
  - **The export can receive a copy twice**, when it took the copy and its answer did not arrive in time. ClickHouse is not affected.
- **A dead or slow export collector does not hold back or repeat a ClickHouse write.** Two limits: with ClickHouse away as well, the copies take room
  in memory (above); and a collector that is stopped while the export accepts connections and does not answer needs up to its whole grace period
  (30 seconds, the audit collector 60). A pipeline hands each batch to every exporter in it, and an error from any
  of them goes back up the pipeline; if it reached an OTLP receiver, the client would send the batch again and ClickHouse, which had already written it,
  would write it twice. A full queue does refuse a batch, but the refusal stops at the batch step in front of the export exporter (`batch/export`, or
  the `batch` that ends the pipeline): it is logged and counted, and no receiver sees an error. That is why the render fails on a pipeline without one.
  `tests/export-senders-isolation-docker.py` holds this with a real ClickHouse and the rendered config: with the endpoint refusing connections, and
  with it accepting them and never answering, every table has every record once and the same rows as with the export off, also when the export's queue
  overflows; without the batch step the refusal reaches the receiver and rows are stored twice (the control). The same test takes the export away for 30
  seconds, for 10 minutes, and together with ClickHouse, and compares what arrives with what the collector counts.
  Watch `otelcol_exporter_enqueue_failed_*`, `otelcol_exporter_send_failed_*` and `otelcol_exporter_queue_size` with
  `exporter="otlp_grpc/export"` (and `otlp_grpc/export-audit`): they count the copy that did not leave, not rows in ClickHouse.
- **`k8s.namespace.name`** is what the export collector filters on, and the senders stamp nothing new. Per forwarded pipeline, as
  measured by `tests/export-senders-routing-docker.py` (the agent's rendered config, `k8sattributes` read from the config because it
  needs the API server): `logs` (filelog's container parser) and `metrics/agentgateway`, `metrics/clickhouse` (the scrape's
  discovery labels) carry it themselves; `logs/audit`, `logs/gateway`, `logs/otlp-sources` and `metrics/otlp` get it from
  `k8sattributes`, from the connection (see "Identity of pushed telemetry"); data from a sender the agent cannot identify carries the
  sender's claim and `krateo.identity.unverified=true`, which the export collector drops. **`logs/gateway-audit`, `metrics/slo`,
  `metrics/gateway-audit-excluded` and `metrics/gateway-refused-hop` do not carry it**. The first has no k8sattributes (its records
  leave the gateway without a namespace, and a namespace a sender claims there is deleted); the SLO span metrics keep only
  `service.name` on purpose (`transform/slo-resource`, aggregated across namespaces); the two counters aggregate across callers with one
  resource attribute, `service.name`. For the export collector these are data with no namespace (`scope.unscoped`). Pod labels
  arrive under the raw label key (the rendered `tag_name` is `$1`), not as `k8s.pod.labels.<key>`.
- Tests: `tests/export-senders-render.py` (off by default, the intended pipelines, every guard, the schema),
  `tests/export-senders-routing-docker.py` (each pipeline's data on the right port of a stand-in, audit on its own
  port only, every rendered config passes `validate` in its image) and `tests/export-senders-isolation-docker.py`
  (workflow `check-export`).

### `krateo_audit` retention (732 days, 0.1.62)

The `clickhouse/audit` exporter's `ttl` defaults to `17568h`, 732 days (24 months always fit, across 29 February 2028; 730 days from 0.1.56 to 0.1.61): two years, a common minimum for security
logs (`otel_logs` keeps 7). The exporter's `create_schema` is `CREATE TABLE IF NOT EXISTS`, so the value applies when
the table is **created**. A `krateo_audit` that already exists keeps the TTL it was created with (365 days before
0.1.56) until someone runs, once, as a user that holds ALTER MODIFY TTL on it:

```sql
ALTER TABLE krateo_audit MODIFY TTL toDateTime(Timestamp) + toIntervalMonth(24);
```

Nothing in this chart alters a table, and no exporter or schema Job here re-applies a TTL. Read what the server holds
with `SELECT create_table_query FROM system.tables WHERE name = 'krateo_audit'`.
`tests/otlp-log-routing-docker.py` runs the chart's exporters against a real ClickHouse and reads both TTLs back.

### The gateway audit copy (`logs/gateway-audit`, 0.1.27)

The agent gateway's access log feeds four consumers of the same `otlp` receiver:
- `logs/gateway`: every record to `otel_logs` (7 days), unchanged;
- `logs/gateway-audit`: the acting hops to `krateo_audit` (730 days), projected to writer `gateway`
  of krateo-platformops/audit schema v1, scope `github.com/krateo-platformops/observability/gateway-audit`;
- `logs/gateway-audit-excluded`: the rest, counted (`krateo.gateway_audit.excluded` in `otel_metrics_sum`,
  attributes `protocol`, `mcp.method.name`, `a2a.method`, `http.method`), except the refused hops below;
- `logs/gateway-refused-hop` (0.1.40): the hops the gateway refused before it verified the caller,
  counted (`krateo.gateway.refused_hops` in `otel_metrics_sum`, "gateway refused hop").

**`user.roles` (the gateway's `groups`).** A gateway from 0.8.30 writes `groups`, the caller's groups as a JSON list carried as a string (`["a,b","plain"]`). When `groups` is present and is a list of strings, `user.roles` is exactly that list: no splitting at commas, quotes and non-ASCII names as written, 200 groups complete. A real list of strings, if the gateway ever sends the attribute as an array, is read the same way. `"[]"` (the credential carries no groups) writes no `user.roles` at all, because the audit schema refuses an empty list, and it does not fall back to `team`. An absent `user.roles` therefore means "no groups, or not known"; whoever needs the difference reads the gateway's own row. When `groups` is missing, or present but not a JSON list of strings, the collector falls back to `team` split on `,`; the record is never dropped, and the schema has no marker for roles, so a doubtful value is not marked.
KNOWN LIMIT, only for a gateway before 0.8.30 (no `groups` field) and for the fallback: the gateway writes the caller's groups as text joined with commas, and a group's name may itself contain a comma. Such a group appears as two or more entries, one of which can look like a role the caller doesn't have. The access decision isn't affected (it reads the credential's own list), nor are records of other writers.

**Gateway refused hop (0.1.40).** snowplow's ruling for the gateway writer (krateo-platformops/audit
`docs/schema.md#writers`, audit#49): a hop refused before a verified identity is outside the gateway's
`krateo_audit` rows; the collector counts it as a bounded metric with no identity, path or source
address, by route class and reason. A refusal after the gateway verified the caller is still a denied row.
`transform/gateway-audit-classify` gives such a hop the class `refused`: it was excluded (so it is never
projected), `user` is absent or empty, and the gateway named a reason that is not `Upstream`, either one
of the denial reasons (JwtAuth, Oidc, BasicAuth, APIKeyAuth, ExtAuth, Authorization, RateLimit, Guardrail,
Overload) or any reason on a 401, 403 or 429. The classes are disjoint, so a hop is in exactly one of
`krateo_audit`, `krateo.gateway_audit.excluded` and `krateo.gateway.refused_hops`; the excluded count no
longer includes the refused ones. Measured on a production cluster 2026-11-28: 141 hops in 7 days, all 403 reason
`Authorization`, protocol `http`, empty user.

`krateo.gateway.refused_hops` (sum, one per hop), the only attributes, from fixed lists:

| `route.class` | from the route name |
|---|---|
| `mcp` | `agentgateway-policies-mcp-*` |
| `a2a` | `agentgateway-policies-a2a`, `agentgateway-policies-subagent-*` |
| `llm` | `agentgateway-policies-llm` |
| `other` | any other name, or no route |

| `reason` | from the gateway's `reason` |
|---|---|
| `authorization_failed` | `Authorization` |
| `authentication_failed` | `JwtAuth`, `Oidc`, `BasicAuth`, `APIKeyAuth`, `ExtAuth` |
| `rate_limited` | `RateLimit` |
| `other` | `Guardrail`, `Overload`, any other text |

`http.status` is `401`, `403`, `429` or `other`. The resource is cut to `service.name`. The audit
collector (`auditCollector.enabled`) runs the same two pipelines; a child with no gateway sees nothing.

`transform/gateway-audit-classify` is the one place that decides which records are projected:

| Projected | Excluded (explicit) |
|---|---|
| A2A with an `a2a.method`; MCP `tools/call`, `resources/read`, `prompts/get`; LLM `POST`; **any MCP method on neither list** | MCP `initialize`, `ping`, `notifications/*`, `*/list`, `completion/complete`, `logging/setLevel`, method-less SSE GET and session DELETE; A2A without `a2a.method` (agent cards); LLM `GET`; any request that matched no route |

What each schema key comes from is written next to `transform/gateway-audit` in values.yaml. The
two that need agentgateway-policies >= 0.2.28 are the subject's class in `krateo.audit.delegation`
(`subject_principal`) and the configured target of a hop refused before dialing (`backend_host`).
With older facts the record is still written and names what it lacks in `krateo.audit.incomplete`.
`krateo.request.uri` is not written until the gateway proves no credential can reach the URI (#1251).

**Both access-log shapes (0.1.36).** agentgateway 1.6 renamed its access log's OTLP scope from
`request` to `agentgateway.access` and its HTTP keys to OTel semconv: `http.method` →
`http.request.method`, `http.status` → `http.response.status_code`, `src.addr` → `client.address`
(the peer IP, no port), `http.host` → `server.address`, `http.path` → `url.path` (+ `url.query`),
`http.version` → `network.protocol.version`. `logs/gateway` writes either shape to `otel_logs` as
sent, so a reader of `otel_logs` accepts both (portal agents-cost and obs-trace-detail do). The two
audit pipelines adapt a 1.6+ record to the < 1.6 names first, in `transform/gateway-audit-classify`,
so `krateo_audit` and `krateo.gateway_audit.excluded` are the same from either gateway.

## `charts/otel-collector-tailsampling` — the trace tail sampler

Decides, per finished trace, whether it is stored (installer#402, design in
[observability#118](https://github.com/krateo-platformops/observability/issues/118)). The platform
gateway and snowplow record every request, and this tier keeps what matters. The decision can't be
made at the gateway: agentgateway decides sampling when a request arrives, before any error exists.

- **Topology.** Every node's daemonset sends traces to this chart's **headless** Service through a
  `loadbalancing` exporter keyed on TraceId, so all spans of one trace reach the same replica.
  Without that routing, tail sampling decides on fragments. The headless Service is why
  `service.clusterIP: None`: the exporter's DNS resolver needs one record per replica.
- **Policies** (`config.processors.tail_sampling.policies`; any match keeps the trace):

  | Policy | Keeps |
  |---|---|
  | `error-status` | any span with status ERROR: 5xx, panics, snowplow's failing client calls |
  | `http-status-400-or-more` | any span whose `http.response.status_code` (snowplow) or `http.status` (gateway) is 400 or more. Read from the attribute: a 4xx server span's status is Unset |
  | `outside-sampled-services` | any trace with a span from a service other than the sampled ones: the portal path's `krateo-frontend`, `krateo-agent-gateway-platform`, `snowplow` and `sse-proxy`, and `krateo-alert-provider`'s routine reconcile loop (0.1.5). So reconcile and LLM traces keep today's 100% |
  | `snowplow-stage-failure` | any span with `snowplow.stages.failed > 0` (snowplow#1264): a resolve whose stages failed while the response succeeded. Its status stays Unset, so the two rules above miss it. Absent or 0 doesn't match. Widget responses don't carry it yet (snowplow#1279) |
  | `jwt-shaped-value` | the `sre-jwt-in-traces` pattern in span attributes, status message, resource attributes or event attributes, so sampling never hides a leaked token |
  | `alert-provider-incident` | any trace with an `incident.*` span: alert-provider's RCA path (`incident.fire`, `incident.compare`, `incident.analyze`), kept whole whatever else is in the trace |
  | `audited-write` | any trace with a span carrying `krateo.audit.recorded = true` (installer#415): a request that wrote an audit record, so the audit view's trace link resolves (within the 7-day TTL) |
  | `sample-5pct` | 5% of what's left, hashed on TraceId |

- **Config.** OTLP/gRPC in, one `traces` pipeline out. The chart renders the collector's ConfigMap
  (`templates/configmap.yaml`, 0.1.16) and upstream mounts it, leaving out upstream's default
  `jaeger`/`prometheus`/`zipkin` receivers, `otlp`'s http protocol and its `logs`/`metrics`
  pipelines while they hold upstream's default value; no `null` in `values.yaml`, so Helm 3 and
  Helm 4 render the same. A left-out receiver that a pipeline names is kept (0.1.17), with
  upstream's default unless you set one.
- **When a trace is decided** (0.1.20). `decision_wait: 120s` and `decision_wait_after_root_received: 30s`:
  the decision is taken at min(first span + 120s, root arrival + 30s), where a root is any span with no
  parent. A trace whose root ends last (core-provider's ~35s CompositionDefinition delete, whose root
  carries `provider_runtime.acted`) is decided after its root, so `provider-acted` can match; the usual
  trace is decided ~30s after its root. Children arriving after the decision follow it. Source and
  measurements in `values.yaml`; test `tests/tailsampling-wait-docker.py`.
- **When the pod is replaced** (0.1.34). The node collectors look the addresses up every 5 seconds, so a pod that is told
  to stop keeps serving until they no longer send to it: 40 seconds (`lifecycleHooks.preStop.sleep`, the kubelet's own
  action; the chart needs Kubernetes 1.30 or later). Then it decides what it holds and writes it.
  `terminationGracePeriodSeconds: 75` covers both, and the chart refuses a value under the wait plus 30 seconds.
  - **A node that grants less time.** The shutdown or drain of a node can give a pod less than it asks for (the kubelet's
    graceful node shutdown, `kubectl drain --grace-period`, the notice of a spot machine). Under the wait plus 30 seconds
    (70 with the defaults) the wait uses the time up, and the traces held for the sampling decision aren't sent. Then set
    `opentelemetry-collector.lifecycleHooks.preStop.sleep.seconds` to the granted time minus 30, or, when 30 seconds or
    less are granted, `opentelemetry-collector.lifecycleHooks: null`. A wait under 36 seconds may end while a sender
    with a cached DNS answer still sends to the pod.
  - **A `preStop` of your own** (`exec`, `httpGet`) can't stand beside the wait: a hook has one action, and the chart
    refuses two (`'oneOf' failed`). Take yours out of your values before the update. A `postStart` is not affected.
  - **Not covered:** a pod that ends without notice (its node fails, no memory left), and StatefulSet mode with one replica,
    where the new pod starts only after the old one has ended. Test: `tests/tailsampling-grace-render.py`.
- **Late spans.** `decision_cache` makes a span that arrives after its trace was decided follow that
  decision. snowplow's `GET /refreshes` (SSE) span ends only when the stream closes.
- **The SLIs are not sampled.** They come from the daemonset's `traces/slo` pipeline, which turns
  every snowplow server span into `traces.span.metrics.*` on the node, before anything reaches this
  tier.
- **Schema.** This tier owns `otel_traces`: `create_schema: true` with the same 7-day `ttl` the
  daemonset used. The exporter creates a signal's tables only when that signal's exporter starts, so
  once the daemonset routes traces here it no longer creates them.
- **Export copy (`exportCollector`, 0.1.24).** `opentelemetry-collector.config.exportCollector.endpoint` (empty by
  default; this chart's own key) appends exporter `otlp_grpc/export` (plaintext OTLP/gRPC; since 0.1.33 repeated
  with the settings of the daemonset, `queueBytes` included) after the ClickHouse exporter of the `traces` pipeline, which is after `tail_sampling`: the export
  collector receives the traces the sampler keeps, as ClickHouse does. Empty: byte-identical to 0.1.23's, the chart
  label aside. The spans keep the resource attributes the node agent's `k8sattributes` set before `loadbalancing`
  (so `k8s.namespace.name` arrives intact; the browser spans, which `transform/browser-resource` trims to `service.name`,
  have none). See the daemonset's section ("The export copy") for the isolation measurements;
  `tests/export-senders-routing-docker.py` sends a kept trace through this chart's rendered config to a stand-in.
- **Sizing.** One replica and 512Mi suit a production cluster, a few spans a second. `num_traces` bounds
  what's held in memory for `decision_wait` (3 traces/s x 120s is about 360 resident at worst). Re-size from a production-scale bench before a large
  install.
- **Tested** by `tests/tailsampling-docker.py` (workflow `check-tailsampling`). `otelcol validate`
  doesn't compile the policies' OTTL, so the test runs the pinned image with the chart's own
  policies and checks which traces it keeps.

## `charts/otel-collector-export` — the egress collector (`0.1.3`)

Publishes the platform's telemetry to external OTLP endpoints. Full page: [export.md](export.md).

- **What it is.** One Deployment, `krateo-otel-export`: `4317` takes logs, metrics and traces, `4319` takes audit records
  only (OTLP/gRPC, plaintext, in-cluster). The senders (`otel-collector-daemonset`, `-deployment`, `-tailsampling`) forward
  a copy; this chart holds every endpoint, credential, TLS setting, egress rule and the namespace scope.
- **Required.** `destinations` (list; the render fails while it is empty). Each entry: `name`, `endpoint`, `protocol`
  (`http` or `grpc`), `signals` (subset of logs, metrics, traces, audit; audit is opt-in), `headers` (values from Secrets,
  as environment variables, never in the ConfigMap), `tls` (CA and client certificate from Secrets), `compression`, `timeout`.
- **Credentials from a secret store.** `externalSecrets` (list, default empty): each item renders an ExternalSecret
  (`external-secrets.io/v1`, `creationPolicy: Owner`) that creates the Secret `name`; `storeRef` (`name` required, `kind`
  default `ClusterSecretStore`), `refreshInterval` (default `1h`), `data` (`secretKey`, `remoteRef.key`, optional
  `remoteRef.property`). A destination keeps naming the Secret in `secretKeyRef`, `caSecretRef` or `clientCertSecretRef`; a
  key the item does not produce fails the render. The pod waits (`CreateContainerConfigError`) until the Secret is synced;
  a rotated value is read after a restart.
- **Scope.** `scope.namespaces` (full-match RE2 patterns; empty = the release namespace), `scope.exclude` (`{attribute, matches}`:
  a resource carrying the attribute never leaves; wins over everything) and `scope.unscoped` (telemetry with no
  `k8s.namespace.name`); anything else is dropped before the exporters.
- **Network.** `networkPolicy`: ingress on 4317 and 4319 from `peers` (default: the release namespace's pods); egress DNS
  plus `egress` (`{cidr, ports}`); none listed means nothing leaves.
- **Queue on disk.** `delivery.queueStorage` (`enabled`, default false; `size`, `storageClassName`, `queueBytes`, `fsync`, `fileCheck.image`): a
  StatefulSet with a volume per replica instead of the Deployment, and each exporter's queue in a file. See [export.md](export.md), "The queue on disk".
- **What it did not deliver.** `selfTelemetry` (`enabled`, `endpoint`, `intervalSeconds`, `peers`): the metric `krateo_export_records_lost`, pushed to a
  collector that writes to the store. Nothing is sent while `endpoint` is empty. See [export.md](export.md), "Metrics to alert on".
- **No upstream subchart**: the pod's env, Secret volumes and `checksum/config` derive from `destinations`.
- **Tested** by `tests/collector-export-render.py`, `tests/export-docker.py`, `tests/export-queue-storage-docker.py` and `tests/export-loss-counters-docker.py` (workflow `check-export`).
- Lint and the render gates need one valid destination: `charts/otel-collector-export/ci/default-values.yaml`.

## `charts/krateo-otlp-receiver` — a stand-in for an external telemetry system (`0.1.1`)

Full description, and the values on both sides: [otlp-receiver.md](otlp-receiver.md). In a namespace of its own.

- **Required:** `tls.existingSecret.name` and `auth.existingSecret.name` (key `auth.existingSecret.key`, default `token`), or the switches
  `tls.insecurePlaintext` and `auth.insecureNoToken`. The token has at least 32 characters, or the collector does not start; it is read at the start only.
- **Or, with cert-manager and no Secret made by hand:** `certManager.enabled` (`false`), `certManager.duration` (`2160h`), `certManager.renewBefore` (`720h`),
  `certManager.reloadInterval` (`5m`), `certManager.publisher.image`. The sender is then told by its client certificate.
- **Who may send:** `sender.namespace` (`krateo-system`) and `sender.podLabels` (the export's); `sender.egressPolicy` (`false`) adds the matching rule in
  the sender's namespace. `metrics.allowFrom` (`[]`): who may read the counters. `networkPolicy.enabled` (`true`).
- **Keeping the data:** `store.enabled` (`false`), `store.size`, `store.storageClassName`, `store.fileMegabytes`, `store.files`, `store.days`.

## `charts/krateo-store-backup` — ClickHouse backups to an S3-compatible store (`0.1.0`)

Native `BACKUP ... TO S3` of named sets of databases and tables, to any object store that speaks the S3 API. Nothing in it
names a cloud, a region, an endpoint, a bucket or a storage class, and with `sets: []` (the default) it runs nothing. Full
reference: [the chart's README](../charts/krateo-store-backup/README.md).

- **Values.** `s3` (`endpoint`, `bucket`, `prefix`, `region`, `pathStyle`; each overridable per set), `credentials`
  (`existingSecret`, or `externalSecret` rendered at `external-secrets.io/v1`: `storeRef{name,kind}`, `accessKeyId.remoteRef{key,property}`, `secretAccessKey.remoteRef{key,property}`), `clickhouse` (`host`, `port`, `user`, `credentialsSecret`), `sets` (a list: `name`, `databases` and/or `tables`,
  `schedule`, `mode` `full` or `incremental`, `fullEvery`, `retentionDays`, `maxAge`, `suspend`, and optional `s3` and
  `credentials`), `alerting` (`enabled`, `maxAge`, `failedWindow`) and `networkPolicy`.
- **A frequent set (0.1.10, off by default).** A set with `mode: frequent` and `frequent.baseSet: <another set>` takes a copy every few minutes (`schedule: "1-59/5 * * * *"`), an incremental on the newest backup of that set, kept for
  `retentionDays` (3, say). Settings with their defaults: `runSeconds` 240, `backupSeconds` 120, `waitSeconds` 45, `alertInterval` 5m, `cleanupSchedule` `23 * * * *`, `cleanupSeconds` 1200. See the README, "A frequent set".
- **Limits and counts.** `backupTimeoutSeconds` (chart or set; by default `activeDeadlineSeconds` minus 1800) cancels a backup that does not finish and logs reason `backup_timeout` (as does a `max_execution_time` of the ClickHouse user's profile, code 159, with the profile named in the detail); a user at its `max_concurrent_queries_for_user` (code 202) logs `query_limit`, and the chart needs `krateo-observability` 0.1.113 or later, whose backup profile allows 8; `alerting.logRetention` (default 7d) is the log table's TTL, and a `maxAge` that is not shorter than it is refused; `counts.maxSeconds`, `counts.maxMemoryBytes` and `counts.finalMaxRows` (a set: `finalCountMaxRows`, `dayColumns`) bound the row counts in `metadata.json`, which also carry the engine, whether the table merges rows away or has a row TTL, and `count() FINAL` for the merging engines.
- **Earlier copies that are not listed any more (0.1.10, off by default).** With `copiesCheck.enabled: true` each set writes what it finds in the store and what it leaves there (`krateo.backup.copies`; a frequent set in its clean-up), and the alert `<set>-copies-missing` compares one run with the one before, at the same place. What a set clears by its own `retentionDays` is counted. A set's `copiesConfirmedAt` (a UTC time) confirms a wanted removal.
- **One CronJob per set**, `concurrencyPolicy: Forbid`, three containers: plan, backup, finalize. An incremental's base is the
  latest FULL only; a chain is one full and its incrementals. Objects are `<prefix>/<set>/<chain>/<backup>/`, with a
  `metadata.json` written beside each good backup (set, chain, id, kind, times, ClickHouse version, size, and per table
  `rows_before`, `rows_after`, `exact`). A backup is a base only once `system.backups` says `BACKUP_CREATED` and its
  `metadata.json` exists.
- **Counts for a restore check.** `exact: true` means the table was not written during the backup and a restore holds exactly
  `rows_after`; `exact: false` means a restore holds a number from `rows_before` to `rows_after`, inclusive, for a table only appended to.
- **Store retries.** The plan's reads and the write of `metadata.json` are repeated for at least `s3.retry.seconds` (60 s by default) every `s3.retry.pauseSeconds` when the store refuses for a short time (HTTP 5xx, SlowDown, a timeout or a reset connection), never after a refusal or for a missing key; each repeat is logged and counted in the run line's `store_retries`.
- **Retention** is a recovery window (35 days in the examples), not the data's own retention: a backup is a full copy, so a row removed by its TTL after N days can live N + `retentionDays` + the length of one chain (`fullEvery` plus any delay before a full succeeds; "up to six weeks" with the example's 35 days and the default weekly full, calculated from the settings, not fixed). Failed full backups make it longer, because the newest complete chain is never pruned and nothing in the chart bounds it; long-term evidence belongs in a separate write-once export.
- **Restoring into a table that now keeps its rows longer:** the restored parts carry the expiry dates of the backup. Renew them (`ALTER TABLE ... MATERIALIZE TTL`) before expiry runs; the order is in
  the README, "Restoring a backup made with a shorter retention period".
- **Pruning** deletes whole chains only, when the chain's newest backup is older than `retentionDays`, never the newest complete
  chain; a delete the store refuses is logged and does not fail the run.
- **The run line**, one per run: `{"event":"krateo.backup.run","set","result","reason","kind","backup_id","rows","bytes","duration_seconds"}`.
- **Two Alerts per set**: the last run failed, and no successful backup within `maxAge`. The second fires too when no backup has
  ever succeeded or the job never ran: it counts the log pipeline's rows and is gated on a success line in the last `maxAge`.
- **The ClickHouse user** is not created by `krateo-observability` yet. The grants it needs, measured on 26.10.3.7, in the one
  statement a `users.d` user reads (repeat the `BACKUP, SELECT` pair per database or table of the sets; `BACKUP` does not need
  `SELECT`, the chart's row counts do):

  ```
  GRANT BACKUP, SELECT ON <db>.*, BACKUP, SELECT ON <db>.<table>, READ, WRITE ON S3, SELECT ON system.backups
  ```

  `WRITE ON S3` is the grant for `BACKUP ... TO S3`, `READ ON S3` is needed by an incremental (it reads its base), and
  `SELECT ON system.backups` lets the run read its own status. Not measured on a `DatabaseReplicated` database.
- **Secrets.** The keys go to ClickHouse in the BACKUP statement, on the client's standard input, and ClickHouse writes
  `[HIDDEN]` for the secret key in `query_log`; the secret key and the ClickHouse password were found in no log, process
  argument, system table or object (a positive control per place).

## `charts/krateo-sse-proxy`

- **`replicaCount: 1` is deliberate.** sse-proxy is a STATEFUL in-memory SSE hub (each pod
  runs its own ClickHouse poller + client hub). Behind an L4 LoadBalancer with
  `sessionAffinity: None`, a client pins to one backend, so a degraded replica
  deterministically 503s a fixed subset of users on `/notifications` — exactly what broke
  the portal bell. A single hub eliminates the split; the poller starts 30 seconds back
  on restart. (To scale >1: gate readiness on poller health + add session affinity, or move
  to a shared event store.)
- `image`: `registry: ghcr.io` + `repository: krateo-platformops/sse-proxy` + `tag: "1.13.1"`
  (registry split out so a mirror relocation only swaps the host);
  `global.imageRegistry` overrides the registry host for mirror/air-gapped installs.
- `service.type: ClusterIP`, `service.port: 8080`; container port 8080, `/health`
  liveness+readiness probes. Env: `CLICKHOUSE_URL/USER/PASSWORD`, `LISTEN_ADDR :8080`.
- `clickhouse.url:
  http://krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc:8123`,
  `clickhouse.user: default`, password from the `clickhouse-credentials` Secret
  (`passwordSecret.optional: true`).
- **`auth.tokenAudiences` (default `[]`, since 0.1.45)**: further names accepted in a token's audience, rendered as
  `TOKEN_AUDIENCE` after this proxy's own, `<Service>.<namespace>`, which is always in the list. A sign-in token has no audience and is always accepted; a token that authn issued for one service is accepted
  only when it lists one of these names, else `401` with the cause `TokenAudienceMismatch`. The check is in the sse-proxy
  image from 1.12.1; an older image ignores the variable. An entry is for a service that passes its callers' tokens on (snowplow
  does for a RESTAction with `exportJwt`): a caller's token issued only for that service is refused here without it. It means
  that every token issued for that service is accepted here too, also when it is sent directly. The better way is a token
  that names both services in its audience; it needs no entry.
- **`auth.sessionCheckUrl` (default empty = off)**: the address that sse-proxy asks, with the person's own token, whether their sign-in still stands,
  on every route that takes a token (sse-proxy 1.13.0). **Snowplow 1.12.106 or later must run before you set it**: `http://snowplow.<namespace>.svc:8081/refreshes`, without a
  query. **Empty the value before an older snowplow comes back.** With an address that does not send `X-Snowplow-Sign-In` every route answers `503`. How long an answer is used, and what a caller gets, is
  in sse-proxy's own [configuration](https://github.com/krateo-platformops/sse-proxy/blob/main/docs/configuration.md#sign-in-check-signingo--opt-in-off-by-default).
- Renders the fixed-name **`sse-proxy-internal-endpoint` Secret** (`server-url` → this
  chart's own Service) — snowplow RESTActions reference it by that exact name; don't rename.
- `resources`: limits `cpu 500m / memory 256Mi`, requests `cpu 50m / memory 32Mi`. The memory limit is for about 1,000 open streams on one copy;
  `GOMEMLIMIT` is rendered as 80% of it when it is a whole number of `Mi` or `Gi`. Hardened
  securityContext (`runAsNonRoot`, `readOnlyRootFilesystem`, drop ALL caps).
- **`rbacScoping.enabled` (default true, since 0.1.31)** turns on per-caller namespace scoping and
  creates the ClusterRole and binding the proxy needs in this same chart — the flag without the
  grants makes every `/notifications` request answer 500. Without scoping, every signed-in user's
  stream carries events from every namespace; set `enabled: false` to restore that (no ClusterRole,
  and `/audit` answers 503). `verb`/`resource`/`apiGroup`/`cacheTTL` default to the binary's
  (`list events`, core group, 60s).
- **`auditScoping.{verb,resource,apiGroup}` (sse-proxy 1.3.0; default `list auditrecords.audit.krateo.io`
  since 0.1.31, `list` since 0.1.32)** gives `/audit` its OWN SubjectAccessReview, so an audit-read capability is
  distinguishable from events access. Rendered **only when `rbacScoping.enabled` is true**: with
  scoping off the binary refuses `/audit` outright (503 `RBACScopingDisabled`) rather than serving
  every namespace's records, so env that cannot take effect is not emitted. The resource is
  **virtual**: RBAC permits rules on resources with no CRD and SubjectAccessReview evaluates them.
  Cluster-wide admins pass; a tenant reads a namespace's audit rows only after a RoleBinding in that
  namespace grants `list auditrecords.audit.krateo.io`, so it fails closed. `list` is the verb the portal's audit pages use, so one grant opens both. A cluster-wide grant
  resolves to `allowAll` and the caller sees every namespace's rows plus the cluster-scoped ones.
  Set all three to null and `/audit` shares the events permission — the same SubjectAccessReview and
  the same cache; set only some and the rest are inherited from `rbacScoping`.

## Dependencies (what must exist around the stack)

- **The ClickHouse operator** (the `ClickHouseCluster`/`KeeperCluster` CRDs) and the
  **MongoDB community operator** (`MongoDBCommunity`) — the wrapper renders these CRs but
  ships none of their CRDs ([api](./api.md)). Those CRDs and controllers come from the
  `clickhouse-operator` / `mongodb-operator` wrapper charts **in this repo** (their `operator:`
  surface is above); under the installer they are the compositions the wrapper declares as
  dependencies, installed first.
- **Upstream chart deps** (`Chart.lock`): `clickstack 3.8.0` (it bundles `opentelemetry-collector
  0.146.1`, which this chart disables).
- **The `otel-clickhouse-credentials` Secret** (rendered by the wrapper) — both collectors'
  `extraEnvs` reference it.
- **Stable names** via `clickstack.fullnameOverride: krateo-clickstack` — the ClickHouse
  endpoint every consumer hardcodes derives from it.

## Gotchas

- **A behavioral fix MUST ride a version bump.** `core-provider`/helm cache a chart by
  version tag and never re-pull an unchanged version. `0.1.2` was once mutably overwritten
  with the 8Gi ClickHouse change; live clusters kept the cached old artifact and ClickHouse
  OOMed the bell `/notifications` query — the fix was re-shipped as a new version. Never
  overwrite a published version.
- **ClickHouse settings only count under `cluster.spec`.** Upstream clickstack ignores
  top-level `clickhouse.resources` / `clickhouse.image` / `clickhouse.persistence` /
  `clickhouse.extraVolumes` (clickstack 3.6.0 and later refuse the first three at render time, and the
  schema no longer declares them; the keys it reads are `clickhouse.cluster.spec.dataVolumeClaimSpec`,
  `containerTemplate.resources` and `containerTemplate.image.tag`, which the schema does declare).
  Before 3.6.0 a top-level `resources:` was INERT and silently left
  ClickHouse at the operator default (~1Gi) → OOM; an `extraVolumes` ConfigMap mount is a
  dead object (why the `/events` handler moved into `settings.extraConfig` in `0.1.6`).
- **Retention TTLs are load-bearing.** With no TTL the `otel_*` tables + `system.*` logs
  filled the 10Gi volume in 8 days → inserts failed with code 243 → the collectors
  OOM-crash-looped → telemetry dead (2026-07 incident). The paired fixes: 15Gi
  `dataVolumeClaimSpec`, 3-day system-log TTLs (wrapper `0.1.9`), `ttl: 168h` in both
  collectors' clickhouse exporter (`0.3.3`/`0.1.5`). `ttl` applies only at table CREATION
  (`CREATE … IF NOT EXISTS`); pre-existing tables need a live `ALTER TABLE … MODIFY TTL`.
- **sse-proxy is single-replica on purpose** (above).
- **otel credentials are the ClickHouse user's.** Since `0.1.112` `otel-clickhouse-credentials` IS the `otelcollector`
  user's Secret (the server reads its password from the same key), so they cannot differ; a collector that
  started before a rotation keeps the old value until it restarts.
- **Keep the bundled otel-collector disabled.** Re-enabling `clickstack.otel-collector`
  brings back the crashlooping OpAMP collector and duplicates ingestion without
  `krateo.io/composition-id`.
- **Don't declare the prometheus receiver on the minimal image.** The collector
  type-validates declared receivers even when unused — `unknown type: "prometheus"` →
  CrashLoopBackOff (why it is nulled, not gated).
- **The composition types are generated, not authored.** Change the chart values /
  `values.schema.json` surface and let `core-provider` re-derive the CRD ([api](./api.md)).

## How many API requests HyperDX accepts: `clickstack.hyperdx.config.EXTERNAL_API_RATE_LIMIT_MAX` (0.1.136)

How many API requests a minute HyperDX accepts for each key: `"600"` by default, a text of digits, at least `"100"`. HyperDX answers more with `429` until the minute has passed. It holds for
`/api/v2` only; sign-in and HyperDX's own pages do not use it. alert-provider reads its alerts over this API with one key, once a minute (its `config.reconcileInterval`): 3 requests for a pass, 1 for each
alert, 1 more for each metric alert and 1 more for each alert with `groupBy`. With HyperDX's own default of 100, that is reached with about 80 alerts, and then every alert waits
for the next minute (`Synced` is `False`, reason `ReconcileDeferred`), so incidents open and close later. A change restarts HyperDX.

The key sits in `clickstack.hyperdx.config`, which is merged with your own keys, and not in `clickstack.hyperdx.deployment.env`, where an own list replaces the chart's.
`templates/hyperdx-api-requests-guard.yaml` refuses that name in the env list, because it would win.

## HyperDX may notify alert-provider inside the cluster (0.1.123)

HyperDX 2.46 refuses a notification whose host resolves to a private or reserved address ("Webhook URL resolves to a private or reserved address"), which
includes every service in the cluster, unless the host is listed in `WEBHOOK_HOSTNAME_ALLOWLIST`. The chart sets it in `clickstack.hyperdx.deployment.env`
to exactly `krateo-alert-provider.krateo-system.svc`: the host alert-provider writes into its webhook. Its chart fixes the Service name and the namespace
(`krateo-alert-provider` in `krateo-system`, whatever the release name) and sets no `WEBHOOK_TARGET_URL`, so the entry does not follow the namespace of this release.
HyperDX matches a name exactly or as a suffix with a dot, so `...svc.cluster.local` is a different name: whoever installs alert-provider another way names
that host here. `templates/hyperdx-webhook-guard.yaml` refuses an own value that is too wide: a wildcard, an empty entry, fewer than three labels, a bare
suffix (`svc`, `cluster.local`, `svc.cluster.local`) or a whole namespace (`<ns>.svc`). A componentValues override of `env` replaces the whole list; without the
entry HyperDX refuses the notification as before, and NOTES.txt says so.
