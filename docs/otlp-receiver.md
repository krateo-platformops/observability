---
type: Configuration
title: observability — a receiver that stands in for an external telemetry system
description: What krateo-otlp-receiver is, how to install it, the values on both sides that connect the export to it, how to see that something arrives, what does not arrive while it restarts, how to take it away, and what it does not show.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-otlp-receiver
tags: [export, otlp, opentelemetry, receiver, test, networkpolicy]
timestamp: 2027-01-01T00:00:00Z
---

# A receiver that stands in for an external telemetry system

`krateo-otlp-receiver` is one OpenTelemetry collector that takes OTLP (gRPC on 4317, HTTP on 4318) and **counts** what arrives. With it the
export ([export.md](export.md)) can be shown end to end before a real destination exists.

**What it does not show.** It runs in the same cluster. It shows that the export selects, authenticates and forwards. It does not show that data
leaves the cluster: the way out, its firewall, a public certificate and the other system's limits are tested only with the real destination.

## Install

It needs a namespace of its own (the render refuses `krateo-system` and the sender's namespace) and two Secrets that exist beforehand:

- a `kubernetes.io/tls` Secret with a certificate for `krateo-otlp-receiver.<namespace>.svc`, from any CA. The export needs that CA's certificate;
- a Secret with the token alone: letters and digits, at least 32, **without** the word `Bearer` and without a line break at the end.

```bash
TOKEN=$(openssl rand -hex 32)
kubectl -n otlp-receiver create secret generic otlp-receiver-token --from-file=token=<(printf %s "$TOKEN")
```

```yaml
# krateo-otlp-receiver, release namespace otlp-receiver
tls:
  existingSecret: {name: otlp-receiver-tls}
auth:
  existingSecret: {name: otlp-receiver-token, key: token}
sender:
  namespace: krateo-system     # where the export runs
  egressPolicy: true           # see "The network"
```

**The form of the token is checked at the start.** With an empty value, or one shorter than 32 characters, the collector ends before it opens a port:
the pod does not become Ready, and its log names `the_token_needs_32_characters` and the length, not the value. The value is compared whole, so a value
in another form (with `Bearer ` in front, with a line break) lets in nobody who does not know it, but the right sender is refused with 401. So look once
that data arrives ("See that it arrives"), not only that the pod is Ready.

**The token is read at the start only.** To change or withdraw it, change the Secret **and** restart the pod
(`kubectl -n otlp-receiver rollout restart deploy/krateo-otlp-receiver`): until then the old one stays valid. The export reads its
Secret at the start too: change the token there as well and restart the export's pod. A renewed certificate is read within an
hour, without a restart (a setting of the collector; not covered by the tests).

**Who can read what.** Everybody who may read Secrets in this namespace, create a pod in it or open a shell in the receiver's pod can get the token, the
certificate's key and, with `store.enabled`, the data. Who may only read logs sees the totals. Give nobody else rights in this namespace.

`tls.insecurePlaintext: true` and `auth.insecureNoToken: true` switch TLS and the token off. A token over plaintext is refused, on both sides.

## Certificates without hand-made Secrets

From 0.1.1, with cert-manager in the cluster, nobody has to make a certificate or a token. Everything above about the two Secrets then does not apply:

```yaml
# krateo-otlp-receiver, release namespace otlp-receiver
certManager:
  enabled: true
sender:
  egressPolicy: true           # see "The network"
```

```yaml
# otel-collector-export 0.1.11 or later, in krateo-system
destinations:
  - name: stand-in
    endpoint: https://krateo-otlp-receiver.otlp-receiver.svc:4318
    protocol: http
    signals: [logs, metrics, traces]
    tls:
      caSecretRef: {name: krateo-otlp-receiver-server-ca-public, key: ca.crt}
      clientCertSecretRef: {name: krateo-otlp-receiver-client}
      reloadInterval: 5m
delivery:
  retryMaxElapsedTime: 900s    # longer than a change of the client CA's key takes, see "Renewal"
```

**Who is let in:** a sender that shows a certificate of the client CA, over TLS. There is no token. This CA exists for this pair only, and its issuer signs for
the sender's namespace only. So these can send, as far as the network lets them reach the port:

- who may create a `Certificate` in the sender's namespace, read its Secrets, create a pod in it or open a shell in the export's pod;
- who may change the ConfigMap `krateo-otlp-receiver-client-ca-public` in the receiver's namespace: with another CA in it, the receiver accepts that CA's
  certificates.

The certificate is checked when a connection is opened, not again later. **To shut out a certificate that got into other hands,** change the client CA's key
("Renewal") and then restart the receiver (`kubectl -n otlp-receiver rollout restart deploy/krateo-otlp-receiver`): until then a connection that is open goes on.

| Object | Namespace | What | Private key in it |
|---|---|---|---|
| Secrets `krateo-otlp-receiver-server-ca`, `krateo-otlp-receiver-server` | the receiver's | the server CA, the receiver's certificate | yes |
| Secrets `krateo-otlp-receiver-client-ca`, `krateo-otlp-receiver-client` | the export's | the client CA, the export's certificate | yes |
| Secret `krateo-otlp-receiver-server-ca-public` | the export's | the server CA's certificate | no |
| ConfigMap `krateo-otlp-receiver-client-ca-public` | the receiver's | the client CA's certificate | no |

**No private key leaves its namespace.** On each side one small pod, `krateo-otlp-receiver-publisher`, has only the public certificate mounted and writes it into
the one object of the other namespace. Its account may `patch` that object by name and nothing else. Who may change one of these two objects decides whom that
side trusts. The pods need the API server: if a namespace denies outgoing traffic by default, allow that.

**Needed:** the `cert-manager.io` API before the install (without it the install fails with `no matches for kind "Certificate"`), and the right to create objects
in the export's namespace too. With `imagePullSecrets`, the Secrets must exist in both namespaces. One such receiver for each export namespace. The pods of both sides wait until the certificates are there.
The chart also makes two Roles, each with `patch` on one object of the other side: the Secret `<release>-server-ca-public` in the export's namespace and the
ConfigMap `<release>-client-ca-public` in the receiver's. Kubernetes lets an account create a Role only with rights it has itself, so whoever installs the
chart needs `patch` on that Secret and on that ConfigMap itself, or `escalate` and `bind` on Roles.

### Renewal

**It needs nobody.** The two certificates are valid for 90 days (`certManager.duration`) and renewed 30 days before the end (`certManager.renewBefore`); both
collectors read the new one within `reloadInterval` after it has reached their pod, for new connections. The two CAs are valid for ten years and renewed after
five with the same key, so the old and the new one verify the same certificates. The export reads the CA at its start only.

**To change the client CA's key on purpose,** delete the Secret `krateo-otlp-receiver-client-ca`, wait for the new one, then delete `krateo-otlp-receiver-client`. Until
the new certificate is everywhere, the receiver refuses the export's new connections: some minutes, up to `reloadInterval` of them for the export to read its
certificate again. The export tries a batch again for `delivery.retryMaxElapsedTime` and then drops it. The 900 seconds above are more than that usually takes, and no
guarantee; the default of 120 seconds is too short. What waits is in the export's memory, so do not restart the export meanwhile, or keep its queue on disk
("The queue on disk" in [export.md](export.md)).

**To change the server CA's key,** or when somebody has deleted its Secret: cert-manager makes a new CA at once, but leaves the receiver's certificate as it is until
that one is renewed, up to 60 days later. Only then does the export stop delivering. So do all of it at once:

1. Delete `krateo-otlp-receiver-server-ca`, wait for the new one, then delete `krateo-otlp-receiver-server`.
2. Wait until the Secret `krateo-otlp-receiver-server-ca-public` in the export's namespace holds the new CA certificate.
3. Restart the export. Until then its new connections fail. Without its queue on disk, what waits in its memory gets one last try and is then lost.

### Uninstall, and install again

**After an uninstall** cert-manager leaves the four Secrets with keys; a later install uses them again. To delete them:

```bash
kubectl -n otlp-receiver delete secret krateo-otlp-receiver-server krateo-otlp-receiver-server-ca
kubectl -n krateo-system delete secret krateo-otlp-receiver-client krateo-otlp-receiver-client-ca
```

An install after that has two new CAs: an export that still runs from before has to be restarted once the Secret `krateo-otlp-receiver-server-ca-public` is filled again.

### From hand-made Secrets to cert-manager

An upgrade from 0.1.0 restarts the receiver and changes nothing else. To change a receiver that runs, both sides need new values, and for some minutes the receiver does not run or
refuses the export. What the export takes in that time arrives afterwards **only if its queue is on disk**: its pod is replaced in step 3.

1. On the export, with its present destination: `delivery.queueStorage.enabled: true` and `delivery.retryMaxElapsedTime: 900s`. Wait until its pod is Ready.
2. On the receiver: `certManager.enabled: true`, and take out `tls.existingSecret` and `auth.existingSecret` (both together are refused). The old pod ends first; the
   new one waits for the certificates. Wait until it is Ready and the Secret `krateo-otlp-receiver-server-ca-public` in the export's namespace has `ca.crt`.
3. On the export: take out `headers`, and set `tls` as in the values above. Keep the destination's `name`, because the queue belongs to it.

Steps 2 and 3 together must take less than `retryMaxElapsedTime`. The receiver's counters begin at zero in step 2. The way back is the same in the other
direction, the receiver first. Without the queue on disk, remove the destination and the receiver ("Take it away") and install them again: what the platform writes in
between does not reach this receiver. The platform's own store is not affected either way.

With Helm by hand: `helm upgrade --reuse-values` from 0.1.0 works as long as `certManager` stays off. To switch it on, give all your values again, or use
`--reset-then-reuse-values`: with `--reuse-values` the chart's defaults for `certManager` are missing, and the render says so.

## Connect the export

With `certManager.enabled` the values are in the section above. Otherwise a third Secret, in the **export's** namespace, holds the header's value with the word `Bearer` in front, and the CA:

```bash
kubectl -n krateo-system create secret generic otlp-receiver-access \
  --from-file=authorization=<(printf 'Bearer %s' "$TOKEN") --from-file=ca.crt=ca.crt
```

```yaml
# otel-collector-export
destinations:
  - name: stand-in
    endpoint: https://krateo-otlp-receiver.otlp-receiver.svc:4318
    protocol: http
    signals: [logs, metrics, traces]    # add audit to send the audit records too
    headers:
      - name: Authorization
        secretKeyRef: {name: otlp-receiver-access, key: authorization}
    tls:
      caSecretRef: {name: otlp-receiver-access, key: ca.crt}
delivery:
  retryMaxElapsedTime: 900s             # see "While it is away"
```

For gRPC: `protocol: grpc` and `endpoint: krateo-otlp-receiver.otlp-receiver.svc:4317`. Order: the receiver first, then the export.
Leave the receiver's namespace out of the export's `scope.namespaces`, or its own log lines are counted too.

## The network

- **In:** only pods in `sender.namespace` with `sender.podLabels` (the export's by default), on 4317 and 4318. The counters on 8888 only for
  `metrics.allowFrom`, which is empty.
- **Out:** nothing, not even DNS.
- **The export's side:** the export's own policy allows destinations by address block. Cilium does not match pods by address, so a block with the
  receiver's address has no effect there. `sender.egressPolicy: true` renders a policy in the export's namespace that selects both sides by label, which
  works with every plugin that applies NetworkPolicy. Leave it off when the export runs with `networkPolicy.enabled: false`: its pods would
  then have this one way out and no other.

## Switch the export to another destination

Nothing but these values of `otel-collector-export` changes: `destinations[].endpoint`, the Secret's name in `destinations[].headers[].secretKeyRef` and in
`destinations[].tls.caSecretRef`, and `networkPolicy.egress`, the allowed address range (empty for the receiver in the cluster, where `sender.egressPolicy`
does it). The same values, set back, lead to this receiver again. `tests/otlp-receiver-kind.py` does both, with a second receiver **outside the cluster on the
same machine**, with an address, a CA and a token of its own. That is not across the internet.

A real destination with a public certificate needs no `caSecretRef`: remove it. What waits in the export's memory at the switch may not arrive. With its queue on
disk, give the new destination another `name`: what waits belongs to the name, and would go to the new address (not covered by the tests).

## See that it arrives

Once a minute the totals are in its log (`kubectl -n otlp-receiver logs deploy/krateo-otlp-receiver`): one line with
`otelcol_receiver_accepted_log_records{transport=http} 1234` and the same for metric points and spans, `audit_records`, and `otelcol_process_uptime`, the seconds since these counters began. No text of a record is
in that log, also not when a request is refused.

The counters themselves: `kubectl -n otlp-receiver port-forward deploy/krateo-otlp-receiver 8888`, then `http://localhost:8888/metrics`:

| Counter | What |
|---|---|
| `otelcol_receiver_accepted_log_records{receiver="otlp"}` | log records, audit records included |
| `otelcol_receiver_accepted_metric_points{receiver="otlp"}` | data points |
| `otelcol_receiver_accepted_spans{receiver="otlp"}` | spans |
| `otelcol_processor_filter_logs_filtered{filter="filter/audit"}` | of the log records, those with `event.name` = `audit` |
| `otelcol_receiver_refused_<kind>{receiver="otlp"}` | not taken, because memory or the disk was full; the sender tries again. Also in the log's totals |
| `otelcol_process_uptime` | seconds since the start; smaller than a minute ago = all counters began at zero again |

Names may end in `_total`, the uptime in `_seconds_total`. A counter appears with its first record. `receiver="prometheus/self"` is the receiver
reading its own counters. To compare, take `otelcol_exporter_sent_<kind>` of the export over the same time. A batch whose answer did not come back is sent
again and counted twice.

**What these numbers do not show:**

- **A refused login.** A request with a wrong token or without one, or one that is not valid, is in no counter and no log line of the receiver: it looks
  like no data. Look at the export: its log, and `otelcol_exporter_send_failed_<kind>`.
- **A restart.** The counters begin at zero, and what came in the last minute before it was never in the log. Look at the uptime and at the pod's restarts;
  `kubectl -n otlp-receiver logs --previous deploy/krateo-otlp-receiver` has the totals of the container before. After an upgrade that log is gone.
- **Audit records without `event.name`.** The export tells audit records by the port they came in on, the receiver by this attribute. If the export's
  `fields.audit` leaves it out, they are counted as log records and not as audit records.
- **Audit records of a refused batch.** With `store.enabled` and a full disk, a batch is tried again and its audit records are counted at every try. While
  `refused` grows, the audit total is too high.

## While it is away

There is one replica, and an upgrade stops it before it starts the new one. What arrives in that time is the sender's job: the export keeps it in its queue
and tries again for `delivery.retryMaxElapsedTime`, 120 seconds by default. Raise that for a longer interruption; for a restart of the export itself see
"The queue on disk" in [export.md](export.md).

It is made for a demonstration, not for load: more data at a time than its memory limit holds ends the container, and its counters begin again. Only a sender
with the token can cause that, because the login is checked before the data is read. No load is tested.

## Keeping the data

`store.enabled: true` (off by default) also writes everything to files on a volume, as OTLP JSON. **The volume then holds the same personal data as the
source**, without the source's access rules: decide who may read it, and for how long.

| Value | Default | What |
|---|---|---|
| `store.size` | `2Gi` | the volume; less than `fileMegabytes` x (`files` + 2) is refused. An existing volume cannot be made smaller |
| `store.storageClassName` | the cluster's default | cannot be changed for an existing volume |
| `store.fileMegabytes` | `100` | a file of this size is closed and a new one begun |
| `store.files` | `10` | so many closed files are kept |
| `store.days` | `7` | a closed file older than this is deleted |

Number and age are looked at when a file is closed and at a start. **The file being written has no age limit**: with little traffic it can hold older data.
To be sure that everything is gone, delete the volume (next section, step 2).

## Take it away

1. Remove the destination from the export (with no destination left, remove the export). Otherwise it keeps trying and counts failures.
2. `helm -n otlp-receiver uninstall <release>`: this also deletes the claim and the policy in the export's namespace. The volume goes with
   the claim only if its StorageClass has `reclaimPolicy: Delete`. With `Retain` the data stays: look with `kubectl get pv` and delete it by hand.
3. Delete the three Secrets and the namespace. With `certManager.enabled`: the four Secrets named in "Uninstall, and install again".

## Tests

`tests/otlp-receiver-render.py` (what is refused, what is rendered) and `tests/otlp-receiver-kind.py` (both charts on kind: exact numbers, the network, the
token and its Secret in the wrong form, the log, two minutes away, the store, the switch to a receiver outside the cluster, and uninstalling) and
`tests/otlp-receiver-certificates-kind.py` (certificates from cert-manager: who is let in, renewal, an upgrade, uninstalling and installing again, the change from hand-made Secrets and back), all in the workflow `check-export`.
