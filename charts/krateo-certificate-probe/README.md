# krateo-certificate-probe

A CronJob that reads the certificate each public address of the platform **really serves** and writes one JSON line per
certificate. Off by default. It has no image of its own: a script and a jq program in the chart's ConfigMap, run on an upstream
image that carries kubectl, openssl, jq and bash, pinned by digest.

## What it looks at

- **Addresses come from the Gateway API**: the listeners of every Gateway (HTTPS, and TLS passthrough) and the hostnames of the
  HTTPRoutes attached to them, in all namespaces, so addresses of tenants are covered. It needs no knowledge of who owns them.
- **One connection per certificate.** Listeners of one Gateway on one port that name the same `certificateRefs` are one
  certificate (a host listener and its wildcard listener usually share one Secret).
- **A wildcard listener** has no name to ask for; the probe takes one concrete hostname (the first, sorted) of an attached
  HTTPRoute that the wildcard matches. A certificate with no such name is counted in `skipped` on the run line, never silently.
- **Listeners that share a certificate are asked for ONE name only.** A second hostname on the same Secret that the certificate
  does not cover is not shown by `name_match` (only the name asked for is checked); `days_left`, `chain_valid` and `issuer` are
  right for all of them, because it is one certificate.
- Extra fixed addresses: `addresses` in the values (name and port), probed too, with no `gateway` field.
- The server name asked for (SNI) is always the name; the certificate is read whatever is wrong with it (name, chain, date).

## The log lines

One flat JSON object per line on stdout, nothing else on stdout. Unknown fields are left out, never `null`. No free text.

```json
{"event":"krateo.certificate.probe","address":"app.example.com:443","gateway":"ns/name","days_left":21,"name_match":true,"chain_valid":true,"issuer":"CN=Example CA,O=Example","not_after":"2027-01-10T12:00:00Z","result":"ok"}
{"event":"krateo.certificate.probe","address":"app.example.com:443","gateway":"ns/name","result":"failed","reason":"connect"}
{"event":"krateo.certificate.probe.run","result":"success","checked":12,"failed":1,"skipped":0}
```

- `days_left` is a whole number, rounded down, negative when expired. `result: "ok"` means the probe read a certificate, not that
  the certificate is good. `chain_valid` is judged without the clock (expiry is `days_left`'s job), against the image's roots or
  `trust.caConfigMap`; `name_match` is whether the certificate names the address.
- `reason` of a failed line is one of `dns`, `connect`, `timeout`, `tls_handshake`, `no_certificate`.
- The run line is written once per run, whatever happens, last. `result` is `failed` when the program could not do its job
  (it could not list Gateways or routes, or it broke; the Job then fails too); an address that does not answer is a failed
  probe line and the run is still `success`. `checked` counts certificates tried, `failed` those that did not answer, `skipped`
  those with no name to ask for and those past `maxAddresses`.
- With no Gateway API in the cluster there is nothing to probe: one run line, `success`, `checked` 0.

An alert on silence is the point of the run line: no run line in a day means the program did not run.

## Limits and what it can reach

- It connects only to the **port of a listener**, makes one TLS handshake and sends no HTTP request: no redirect is followed and
  no body is read. A route that points at an odd hostname can make it open a connection to whatever that name resolves to, on
  that port, nowhere else; the network policy excepts private, link-local and metadata ranges by default (`networkPolicy.except`)
  and opens only `networkPolicy.ports`. If your gateways sit on a private address, remove that range from `except`, or use
  `connectVia: gateway-status`.
- A connect and a handshake each have `connectTimeoutSeconds`; one certificate costs at most about three times that;
  `maxAddresses` caps the run and the render refuses a cap that cannot fit in `activeDeadlineSeconds`.
- Non-root, read-only root filesystem, no capabilities, small resource limits.
- The ClusterRole is `get` and `list` on `gateways` and `httproutes`, plus `get` on the two discovery documents `/apis` and
  `/apis/gateway.networking.k8s.io/*` (named so the chart does not rely on `system:discovery`), and nothing else: **nothing on Secrets**.
  Discovery reads those two documents; it does not use `kubectl api-resources`, which asks every API group and fails when an
  unrelated aggregated API is down. `rbac.create:
  false` switches it off.
- Can the pod reach the public address from inside the cluster? Not always (no hairpin). `connectVia: gateway-status` connects
  to the address in the Gateway's status with the name as SNI; the price is that DNS is not tested.

## Tests

`helm unittest charts/krateo-certificate-probe`, and `tests/probe-docker.py`, which runs the real script in the chart's image
against TLS servers it starts (5 days left, wrong name, self-signed, expired, wildcard, shared certificate, refused, silent,
not TLS, no DNS record, the cap, no Gateway API, a program that cannot list), then against seventeen mutants of the script and the
jq program, each of which must make a case fail.
