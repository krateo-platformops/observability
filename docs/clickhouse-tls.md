---
type: Configuration
title: observability — TLS between ClickHouse (and Keeper) and their clients
description: >-
  TLS on the ClickHouse and Keeper servers as an option, off by default: the values, an existing Secret or a
  cert-manager Certificate, the order to switch it on and the way back, and what a certificate renewal does.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [clickhouse, keeper, tls, certificates, cert-manager, operator, observability]
timestamp: 2026-12-24T00:00:00Z
---

# TLS between ClickHouse (and Keeper) and their clients

TLS on the servers is an **option, off by default**. Off, the chart renders exactly what it rendered
before. This change is the **server** side only: it opens the secure ports and serves a certificate. A client moves to a secure port
through its own chart's values.

## What it does

The switches are the ones of the ClickHouse operator's custom resources (`spec.settings.tls`, clickhouse-operator 0.0.7), set where the
chart's other pass-through values are:

```yaml
clickstack:
  clickhouse:
    cluster:
      spec:
        settings:
          tls:
            enabled: true            # opens 9440 (native, TLS) and 8443 (HTTPS) beside 9000 and 8123
            required: false          # true closes 9000 and 8123
            serverCertSecret: {name: clickhouse-server-tls}      # keys tls.crt and tls.key
            caBundle: {name: clickhouse-server-tls, key: ca.crt} # what the server trusts (needed once Keeper has TLS on)
    keeper:
      spec:
        settings:
          tls: {enabled: true, required: false, serverCertSecret: {name: keeper-tls}}   # Keeper's secure port is 2281
```

Nothing is written to the custom resources while these are unset, so an install that does not use them is unchanged, also when its
values predate the option or hold `null`. The chart refuses, at render time, what the operator would otherwise reject late: a value that is not
`true` or `false`, `required` without `enabled`, `enabled` without `serverCertSecret.name`, a `caBundle` without its key, an unknown key.
There is no switch that skips verification.

Create the Secret first, then switch the option on. If `enabled` names a Secret that does not exist, the new ClickHouse pod stays in
ContainerCreating with every port closed until the values are taken out again. The name of the Secret alone, without `enabled`, changes
nothing and restarts nothing.

`enabled` and `required` are separate on purpose: `enabled` adds the secure ports and leaves the plain ones open, so a client that has
not moved keeps working; `required` closes the plain ones and is set last, on its own.

## The certificate

Either an existing Secret (any tool that writes `tls.crt` and `tls.key` into one works), or a cert-manager Certificate from an issuer
you name:

```yaml
clickhouseTls:
  certificate:
    enabled: true
    issuerRef: {name: my-issuer, kind: ClusterIssuer}
    duration: 2160h        # optional
    renewBefore: 720h      # optional
    clickhouse: {extraDnsNames: []}
    keeper: {extraDnsNames: []}
```

One Certificate is rendered for each resource that **names** a Secret in `serverCertSecret.name`, whether or not `tls.enabled` is true yet,
and it is written to that Secret, so the two cannot disagree. This is what lets the certificate be made and checked first (see the order below).
The chart refuses `certificate.enabled` when no resource names a Secret, and when ClickHouse and Keeper name the **same** Secret (two
Certificates would write one Secret): give each its own name, or turn `certificate.enabled` off and supply one Secret that holds every
name. ECDSA P-256, usages `server auth` and `digital signature`, the key renewed with the certificate. The names are the resource's headless
Service in every form a client may use (`<svc>`, `<svc>.<namespace>`, `<svc>.<namespace>.svc`, `<svc>.<namespace>.svc.<clusterDomain>`), the same
under a wildcard for the pods, and `localhost`, plus your `extraDnsNames`. A wildcard alone would not match the bare Service name, which is why
the bare forms are listed.

Renewal: when the Secret changes, the server serves the new certificate without a restart (a Secret volume is refreshed by the kubelet
within about a minute). A client trusts the CA, not the certificate, so a renewal under the same CA changes nothing for it.

## Order, and the way back

1. **Upgrade 1, the certificate only.** Name the Secret (`serverCertSecret.name`) and set `clickhouseTls.certificate.enabled`, leaving
   `tls.enabled` unset. Wait until the Certificate is `Ready` and the Secret exists (`kubectl get certificate`). A wrong issuer name then
   shows as a Certificate that does not become Ready, with the server untouched.
2. **Upgrade 2, switch it on.** Set `tls.enabled: true` on ClickHouse. **The pods of a resource restart** when any of this changes; with one
   replica the server is unavailable for the restart. Keeper is its own resource with its own restart. Do not set `enabled` before the Secret exists.
3. Check a handshake against 9440 or 8443 with the CA before any client moves.
4. Move the clients, one at a time, each through its own chart's values; give each the CA it must trust.
5. Before `required`, prove that nobody uses the plain ports: `SELECT user, count() FROM system.query_log WHERE event_time > now() - INTERVAL 1 DAY
   AND is_secure = 0 AND type = 'QueryStart' GROUP BY user` (add `AND interface IN (1, 2)` to leave out the interserver and system queries
   you know). Rows left are clients that are still plain. `is_secure` is a column of `system.query_log` in ClickHouse 26.10 (seen on 26.10.3.7) and is in the column list of 26.8; on any other version check `DESCRIBE system.query_log` first.
6. Only when every client is on a secure port, set `required: true` (another restart). The plain ports close and the liveness probe
   moves to the secure native port.

Back: `required: false` (restart, plain ports return), then remove `tls` (restart, secure ports close). A client that is still on a secure
port must have moved back first.

## Keeper

- With Keeper TLS on, ClickHouse reaches Keeper on 2281 over TLS. With Keeper TLS on, ClickHouse needs `caBundle` to verify Keeper's certificate: measured, a ClickHouse without it could not reach a Keeper with TLS required, and with it the connection was `secure://` on 2281 and healthy. The chart therefore refuses Keeper `tls.enabled` while the ClickHouse resource has no `caBundle`. The `ca.crt` of ClickHouse's own Secret is the right CA only if the same CA signed Keeper's certificate; otherwise name a bundle that holds both.

## Not yet covered by the option

- krateo-audit-worm: its jobs that run clickhouse-client have no `clickhouse.tls` switch yet.
- HyperDX (the clickstack subchart): its connection to ClickHouse is not moved by this option yet.

Both come in a later release. Until then, do not set `required` (it closes the plain ports) while either is in use.

## Network rules

This chart creates no network policy for ClickHouse or Keeper. Where policies are enforced, a policy that names 9000 or 8123 for a
client or for the server pods needs the secure port (9440, 8443; Keeper 2281) added before that client moves. Client charts that
derive their egress port from their ClickHouse port value follow it.

## Tests

`tests/clickstack-render.py` (section 9) holds the render: off is unchanged, the refusals each beside a valid control, the Certificate's
names. `tests/clickstack-upgrade-kind.py --tls` upgrades a running stack with TLS on and then holds: plain clients still work, a right CA
is accepted, a wrong CA, no CA and a wrong name are refused, a renewed certificate is served without a restart, `required` closes
the plain ports, and the way back.
