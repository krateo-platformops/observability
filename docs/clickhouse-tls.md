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

0. **Before the first upgrade, let the CA be watched.** The CA is the certificate that every client trusts, and when it ends every client refuses the
   server at the same moment. Put it in a ConfigMap in the namespace of `krateo-certificate-probe`, list it under that chart's `authorities` with the servers under
   `serverAddresses` (and `networkPolicy.extraEgress` where the policy needs it), and set `defaultAlerts.gates.certificateAuthorities: true` in this chart. Three
   alerts then watch it: `sre-certificate-authority-expires-soon` (60 days), `sre-certificate-authority-expires-very-soon` (21 days or already ended) and
   `sre-certificate-authority-not-readable`. Their runbooks send you to "Changing the CA" below.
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
   moves to the secure native port. `clickhouseEndpoints.portal.tls.enabled` and `clickhouseEndpoints.sandbox.tls.enabled` count here too, each where its reader is in use: with `required` and the switch
   off, that reader's address is a closed port. The render does not refuse this, because a platform may not use that reader.

Back: `required: false` (restart, plain ports return), then remove `tls` (restart, secure ports close). A client that is still on a secure
port must have moved back first; the two readers with a Secret move back with their switches, after `required` is off and before `tls` is removed.

## Changing the CA

- **A renewed certificate from the same CA** needs nothing at the clients: they trust the CA, not the certificate.
- **A new CA** changes what every client must trust. The clients with a CA file read it once, when they start (the Go collectors and sse-proxy when the process starts, `clickhouse-client` when it starts, Node with `NODE_EXTRA_CA_CERTS` when the process is first launched), so a changed CA ConfigMap does nothing to a running client until it is restarted. Every client accepts a file that holds more than one certificate, which is what makes a change without a refusal in between possible. Do it in this order:
  1. Put **both** certificates, the old and the new one, one after the other, into the key of the CA ConfigMap that the clients use. If a `caBundle` is set for the server, give that Secret both certificates too.
     Secrets `clickhouse-portal-endpoint` and `clickhouse-sandbox-endpoint` hold a copy of the CA while their switch is on: upgrade this release (a controller that renders with a lookup does it by itself), and where
     `clickhouseEndpoints.caCertificate` is set put both certificates into that text first. Check that each of the two Secrets has both before step 3. The sandbox check itself reads the ConfigMap in its own namespace: change that one too.
  2. **Restart every long-running client**, so that it reads the file. Collectors: `kubectl rollout restart daemonset/<name>` (node agents), `deployment/<name>` (the cluster, gateway and tail-sampling collectors, and the audit collector without a disk queue) and `statefulset/<name>` (the audit collector with a disk queue), and the tenant shippers; sse-proxy: `kubectl rollout restart deployment/<name>`; HyperDX: `kubectl rollout restart` of its Deployment (the same restart as the one that picks up `NODE_EXTRA_CA_CERTS`). A CronJob needs nothing: each run is a new pod. If `caBundle` was changed, restart ClickHouse and Keeper, one resource at a time (whether the server would read it again without a restart is not measured here).
  3. Only then give the server the certificate issued by the new CA (the Secret named in `serverCertSecret`, or the issuer of the Certificate). The server serves it without a restart within about a minute.
  4. Check: the query of step 5 above (`is_secure`) must keep showing the secure clients, and the clients' logs must show no handshake error.
  5. Last, take the old certificate out of the CA ConfigMap (and the `caBundle` Secret) and restart the clients and the resources once more. Take it out of `caCertificate` too, and upgrade this release again.

## Keeper

- With Keeper TLS on, ClickHouse reaches Keeper on 2281 over TLS. With Keeper TLS on, ClickHouse needs `caBundle` to verify Keeper's certificate: measured, a ClickHouse without it could not reach a Keeper with TLS required, and with it the connection was `secure://` on 2281 and healthy. The chart therefore refuses Keeper `tls.enabled` while the ClickHouse resource has no `caBundle`. The `ca.crt` of ClickHouse's own Secret is the right CA only if the same CA signed Keeper's certificate; otherwise name a bundle that holds both.

## HyperDX

`hyperdxClickhouse.tls` (`enabled` false by default, `port` 8443, `mountPath`, `caConfigMap` name `krateo-internal-ca` and key `ca.crt`) moves HyperDX's connection to the server's HTTPS port.

- What it changes: the connection address in Secret `hyperdx-clickhouse-connections` (`http://<service>:8123` off, `https://<service>:8443` on) and, for an installation that has users, the address HyperDX has stored in MongoDB. The init container `wait-for-clickhouse-connection` writes the stored address, and only after one query on the new address, with the CA, has been answered by the server. Switching back writes `http://...:8123` again, the same way. Only connections of the user `app` to this chart's ClickHouse service are touched.
- The CA is in the pod whether the switch is on or not: an optional volume from the ConfigMap `caConfigMap.name`, mounted at `mountPath`, and `NODE_EXTRA_CA_CERTS` on the app and on the init container. The pod reads the address only when it starts, and a change of the Secret alone starts no pod. So the switch comes with one pod annotation, `krateo.io/clickhouse-tls: "<port>"` in `clickstack.hyperdx.deployment.podAnnotations` (value = `hyperdxClickhouse.tls.port`, `"8443"` by default), which is there while the switch is on and absent while it is off: the render refuses the other cases, saying which line to add or remove. The annotation changes the pod template, so the upgrade that switches (either way, or changes the port) restarts HyperDX by itself. A new CA behind the same file name is not watched: see "Changing the CA" above (HyperDX is on its list of clients to restart; a renewed certificate of the same CA needs nothing). Node reads the CA file when the process starts: the ConfigMap has to exist before the pod that will use it. A file that is not there is a warning only.
- A list you set in `clickstack.hyperdx.deployment` (`volumes`, `volumeMounts`, `env`, `initContainers`) REPLACES the chart's list; the render refuses a pod that lacks these entries, switch on or off.
- The alert checks run inside the HyperDX pod (`clickstack.hyperdx.tasks.enabled` stays false, the chart refuses it), so they use the same stored connection and the same CA.
- Order: 1. the CA ConfigMap, 2. this release (the pod rolls once for the volume and the variable), 3. `hyperdxClickhouse.tls.enabled: true` together with the pod annotation above (the upgrade starts the new pod; it proves the address, rewrites the stored one, then the old pod ends). Before the plain ports are closed (`required`), the server's query log counted by `is_secure` over a full day must show 0 plain queries of HyperDX's login (`app`). With a CA that does not fit, the new pod stays in Init and logs that the certificate is not accepted; the old pod keeps serving and the stored address is not changed.
- Way back: `enabled: false` and remove the annotation (the upgrade restarts HyperDX); the stored address returns to `http://...:8123` and the plain port must still be open. Do not close the plain ports (`required`) while HyperDX is on the plain one.
- Not covered: HyperDX to MongoDB stays plain.

## The readers with a Secret

Two readers take ClickHouse's address and their login from a Secret of this chart: snowplow from `clickhouse-portal-endpoint`, the sandbox check from `clickhouse-sandbox-endpoint`. Their address can be https (`0.1.148`):

```yaml
clickhouseEndpoints:
  portal: {tls: {enabled: true}}       # clickhouse-portal-endpoint
  sandbox: {tls: {enabled: true}}      # clickhouse-sandbox-endpoint
  caConfigMap: {name: krateo-internal-ca, key: ca.crt}   # the default
  caCertificate: ""                    # or the CA as PEM text, which comes first
```

| | `enabled: false` (default) | `enabled: true` |
|---|---|---|
| `server-url` | `http://<headless service>.<namespace>.svc:8123` | `https://<headless service>.<namespace>.svc:8443` |
| `certificate-authority-data` | not there | the CA's PEM as base64 text, as in a kubeconfig (so base64 twice in the Secret's `data`) |
| `username`, `password` | the reader's login | the same |

There is one switch for each Secret, because the two readers belong to different programs and change over, and go back, one at a time.

- **The portal's Secret.** snowplow (read in its source at 1.12.102 and 1.12.113) needs nothing else: it reads the Secret again for a request, trusts only the CA in the key, and checks that the certificate is for the host in `server-url`.
  The certificate this chart asks cert-manager for has that name; one of your own needs `<headless service>.<namespace>.svc`.
- **The sandbox's Secret.** The sandbox check (the blueprint-sandbox chart, read at 0.2.175) has a switch of its own, `verdict.clickhouse.tls.enabled`, and takes the CA from a ConfigMap in its own namespace (`verdict.clickhouse.tls.caConfigMap`, key
  `ca.crt`), not from this Secret. **Set both switches together, and take both back together.** With its switch on and http here it makes no call; with its switch off and https here it does not know the CA and its
  calls fail. In both cases a run gets no verdict, and none is made up. Put the ConfigMap into its namespace first.
- **What is refused at render.** A switch while `clickstack.clickhouse.cluster.spec.settings.tls.enabled` is not true: nothing would listen on 8443. A switch without a CA: no ConfigMap, no such key, an empty one, or a text that is not in PEM form: the BEGIN line, lines of base64 and the END line, each on a line of its own and not indented. A certificate on one line is refused,
  and so is one broken block beside a good one. CRLF line ends are taken. Whether the base64 is a certificate inside is not checked: list all of them with `openssl crl2pkcs7 -nocrl -certfile ca.crt | openssl pkcs7 -print_certs -noout` (`openssl x509` reads only the first one).
  An https address is never written without a CA beside it.
- **A render that has no cluster to ask.** The ConfigMap is looked up at each render. `helm template`, a dry run on the client side and a controller that renders without a lookup find nothing and are refused, also when the ConfigMap is there. Give them the CA as text in
  `caCertificate`. It comes before the ConfigMap, so leave it empty where the lookup works.
- **The ConfigMap disappears while a switch is on.** The render is refused, and with it the **whole release**: nothing of this chart is installed, updated or repaired until the CA is there again. The two Secrets stay as they are and the readers go on
  with their copy. Bring the ConfigMap back, or set `caCertificate`. The same holds for a first installation: create the ConfigMap before it.
- **A change of the CA.** The Secret holds a copy. It follows the ConfigMap at the next upgrade of this release, or the next time a controller renders it with a lookup, and not by itself. So in step 1 of "Changing the CA" (both certificates in the ConfigMap)
  upgrade this release as well, check that the Secret has both, and only then change the server's certificate. Upgrade once more when the old one is taken out. With `caCertificate` you change the text by hand; the alerts on
  certificate authorities watch the ConfigMaps given to the certificate probe and not this text. A renewed
  certificate from the same CA needs nothing.
- **Restarts.** None: the switches change the two Secrets and no other object.
- **Order.** ClickHouse's own TLS first, in an upgrade of its own, then these switches. Before you set `required`, the switch of each reader in use has to be on, or that reader reaches nothing (the render
  does not refuse it). The way back is the reverse: `required` off, these switches off (the sandbox's together with its own), then ClickHouse's TLS off. Before you go back to a chart version before `0.1.148`, take the whole `clickhouseEndpoints` block out
  of the values: the schema of those versions refuses it, also with both switches off.
- **The fixed address elsewhere.** The `servers` entries of `files/sandbox-verdict.openapi.yaml` name both forms; nothing reads them. The Service `krateo-clickstack-api` leads to HyperDX and not to ClickHouse.

## Changing `clickhouseClient.tls`

The schema Job's name covers its whole pod (`0.1.148`), so this value can change, forward and back, without a new chart version. Up to `0.1.147` the name left it out, and Kubernetes refuses to change the pod of a Job (`field is immutable`): change the value there
only together with the chart version.

## Not yet covered by the option

Every chart of this repository that runs a ClickHouse client has the switch. A client from another chart is not covered here: before you set
`required` (it closes the plain ports), count the plain queries in the server's query log as in step 5 above; it names every login that is left.

## Network rules

This chart creates no network policy for ClickHouse or Keeper. Where policies are enforced, a policy that names 9000 or 8123 for a
client or for the server pods needs the secure port (9440, 8443; Keeper 2281) added before that client moves. Client charts that
derive their egress port from their ClickHouse port value follow it.

## Tests

`tests/reader-endpoints-tls-render.py`, `tests/reader-endpoints-tls-docker.py` and `tests/schema-job-name-kind.py` hold the two sections about the readers with a Secret and about `clickhouseClient.tls`. `tests/clickstack-render.py` (section 9) holds the render: off is unchanged, the refusals each beside a valid control, the Certificate's
names. `tests/clickstack-upgrade-kind.py --tls` upgrades a running stack with TLS on and then holds: plain clients still work, a right CA
is accepted, a wrong CA, no CA and a wrong name are refused, a renewed certificate is served without a restart, `required` closes
the plain ports, and the way back.
