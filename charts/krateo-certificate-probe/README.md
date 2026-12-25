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

## The platform's own servers and the CA files (0.1.3)

Both lists are empty by default; with neither set the render and the run line are those of 0.1.2. The lines of Gateway listeners change in one way, below ("The shortest certificate decides").

- `serverAddresses` (name and port): servers of the platform itself, for example ClickHouse's HTTPS (8443) and native secure (9440) ports and
  Keeper's TLS port. The connection is one TLS handshake, as for the Gateways. The name is the one asked for (SNI and name check): use a name
  the server's certificate carries, such as the headless Service name. Their chain is judged against the certificates of the files in
  `authorities`, not the system's roots; their lines carry `"kind":"server"` and no `gateway`. Needs `authorities`.
- `authorities` (ConfigMap name and key): a CA as PEM, one or more certificates in the file. The ConfigMap must be in the release's namespace
  (a volume cannot cross namespaces), is mounted read-only and optional, and is never a Secret. Every certificate in each file is a line:

```json
{"event":"krateo.certificate.probe.authority","configmap":"krateo-internal-ca","key":"ca.crt","fingerprint":"3f9a1c0b7d2e","subject":"CN=Example CA","days_left":412,"not_after":"2028-02-10T12:00:00Z","used":true,"result":"ok"}
{"event":"krateo.certificate.probe.authority","configmap":"krateo-internal-ca","key":"ca.crt","result":"failed","reason":"missing"}
```

  `used` is true when a server probed in the same run sends a chain that this certificate verifies (the intermediates a server sends count: a
  file that holds only the root is `used`), false when servers were probed and none does, and left out when no server was read in the run
  (unknown). Two certificates in one file is a normal state while a CA is being changed (see docs/clickhouse-tls.md): the old one
  is `used: false` once the servers have the new one, and that is a line, not an alarm. `reason` of a failed line is `missing` (the ConfigMap or
  key is not there although it is configured), `empty` (the file has no content) or `unreadable` (no certificate could be read from it). The
  run line gains `authorities` (certificates read) and `authorities_failed` only when the list is set.
- The shortest certificate decides (this also applies to Gateway listeners, whether or not either list is set): for a server (and for a Gateway) that sends an intermediate, `days_left` is the least of the leaf and the
  intermediates it sent, and the line has `"limited_by":"intermediate"` when an intermediate is the one. A root that a server sends is not counted
  here: it is the matter of `authorities`.
- `networkPolicy.extraEgress` (default none): the general egress rule excepts the private address ranges, which is where these servers' pods
  are, so name them: each entry a `to` (the standard NetworkPolicy peers) and `ports`. For ClickHouse and Keeper the peers are the pods of the
  operator's custom resources, selected by the labels the operator puts on them: `clickhouse.com/role` is `clickhouse-server` or
  `clickhouse-keeper`, and `clickhouse.com/cluster` is the name of the ClickHouseCluster (read in the operator's source,
  `internal/controllerutil/labels.go` and the templates of its two controllers, not on a running pod of the version we pin: check with
  `kubectl get pods -n <namespace> --show-labels`). The example is in `values.yaml` under `networkPolicy.extraEgress`.

## Limits and what it can reach

- The certificate probe connects only to the **port of a listener**, makes one TLS handshake and sends no HTTP request (the signing-key check below does send one bounded GET, as it says): no redirect is followed and
  no body is read. A route that points at an odd hostname can make it open a connection to whatever that name resolves to, on
  that port, nowhere else; the network policy excepts private, link-local and metadata ranges by default (`networkPolicy.except`)
  and opens only `networkPolicy.ports`. If your gateways sit on a private address, remove that range from `except`, or use
  `connectVia: gateway-status`.
- **How the policy names the API server** (`networkPolicy.apiServerEgress`, the same names as the platform's own charts):
  - `port` (default): the API server's own TCP port(s), `apiServerPorts: [6443]`, to any destination, with no address. It works on every CNI.
    **It opens that port on every host, inside the cluster and outside (every pod and the internet), and nothing else.** Measured on Cilium 1.20 in
    kind, with kube-proxy and with its replacement: the probe reaches the API server through its Service address and through its node address;
    another port on another pod, the kubelet's port and the Service on port 80 stay blocked. The chart refuses 443 (and any port of
    `networkPolicy.ports`) in this mode, because a port with no address would lift the block on private addresses for the listeners' port, and that
    block protects against a route that points at an inner address. A platform whose API server listens on 443 needs `address`, `cilium` or its own policy.
    Read the port, read-only: `kubectl get endpointslices -n default -l kubernetes.io/service-name=kubernetes -o jsonpath='{.items[0].ports[0].port}'`.
  - `address`: those ports to the CIDRs in `apiServerCIDRs` (an empty list is refused). **Cilium does not match an address that belongs to a node**
    (measured in kind, where the API server is a node: blocked with `/32` addresses, with whole ranges and with `policyCIDRMatchMode=nodes`, also
    after an API server restart); on a managed cluster, where the API server is not a node, this has not been measured.
  - `cilium`: a `CiliumNetworkPolicy` with `toEntities: [kube-apiserver]` on `apiServerPorts`, next to the standard policy (which keeps DNS and the
    listeners). It opens nothing else. The install fails with a clear sentence when the cluster does not serve `cilium.io/v2` `CiliumNetworkPolicy`.
    It was measured only where the API server is a node (kind); on a managed cluster it has not been measured.
  - `apiServerCidrs` and `apiServerPort` (0.1.0) are gone; setting one is refused and names the new key.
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

## A check that every platform has a signing key of its own (`jwksDuplicates`, off by default)

A second CronJob, installed on the **main** platform only. It reads each platform's public key document and writes what it found.

- **Which platforms:** every Gateway with an HTTPS or TLS listener is a platform (the main platform's own Gateway too).
  Its address is the first concrete hostname of an HTTPRoute attached to it whose backend Service is an authn: a Service whose label or
  selector `app.kubernetes.io/name` is `jwksDuplicates.authnAppName` (default `authn`). A Gateway with no such route is **unknown** (`no_authn_route`),
  never skipped. `jwksDuplicates.extraPlatforms` adds platforms that have no route in this cluster (a name without a slash and an https URL),
  the main platform's own authn among them when it is not behind a Gateway of this cluster. There is no list kept by hand.
- **What it sends:** ONE `GET /.well-known/jwks.json` per platform, over https only, on the port of the Gateway's listener; no redirect is
  followed, no credential or cookie is sent, the body is read up to `jwksDuplicates.maxBytes`, one platform after the other, `totalTimeoutSeconds`
  each. It reads a public document. The same private-range block and ports as the probe's apply (`networkPolicy`).
- **Rights:** the probe's role plus `get` and `list` on `services` (only with this check on). The Services are cut down to namespace, name, labels and
  selector the moment they are read. Nothing on Secrets.
- **What it reads:** the sha256 of the decoded `n` of each RSA key; a document with a byte outside printable ASCII (this covers invalid UTF-8),
  not JSON, with no RSA key or with a bad `n`, is unknown. A platform seen twice (two Gateways with one hostname, one extra name twice) is refused,
  both times, as unknown (`same_hostname`, `same_name`), because it would be compared with itself.
- **The lines** (flat JSON, no free text, no key, no hostname): `krateo.jwks.duplicates.shared` (`fingerprint` of 16 characters, `platforms`, `ids`: a Gateway
  as `namespace/name`, or the extra name), `krateo.jwks.duplicates.unknown` (`id`, `reason`: dns, connect, timeout, tls, status, too_large, not_ascii, not_json,
  no_rsa_key, bad_key, no_authn_route, same_hostname, same_name, over_cap), and once per run, last, `krateo.jwks.duplicates.run` (`result`, `platforms`, `read`,
  `unknown`, `shared`; `read` + `unknown` = `platforms`). `result` is `failed` when it could not list Gateways, routes or Services (the Job then fails too).
- **Tests:** `helm unittest`, and `tests/jwks-docker.py` runs the real script in the probe image against HTTPS servers it starts (a good document, 404, a
  redirect, not JSON, an EC key only, invalid UTF-8, a body over the cap, silence, a wrong certificate, a closed port, no DNS record, one key in two
  documents, a second key shared, the same key twice in one document, a route to a Service that is not an authn, two Gateways with one hostname, an extra
  address twice, the cap), then against twenty-four mutants.

## Tests

`helm unittest charts/krateo-certificate-probe`, and `tests/probe-docker.py`, which runs the real script in the chart's image
against TLS servers it starts (5 days left, wrong name, self-signed, expired, wildcard, shared certificate, refused, silent,
not TLS, no DNS record, the cap, no Gateway API, a program that cannot list), then against seventeen mutants of the script and the
jq program, each of which must make a case fail.
