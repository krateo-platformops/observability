# Which platforms there are, and the public address of each one's authn.
#   jq -r -n --slurpfile g <gateways.json> --slurpfile r <httproutes.json> --slurpfile s <services.json> --arg app authn -f jwks-targets.jq
# One tab-separated line per Gateway that has an HTTPS or TLS listener: <namespace>/<gateway> <port> <name> <gateway address>, "-" for an
# empty field. The platform is the Gateway (the main platform's own Gateway too). The name is the first
# (sorted) concrete hostname of an HTTPRoute attached to that Gateway whose backend is an authn Service. A Service is an authn when its
# label or its selector `app.kubernetes.io/name` is $app: a blueprint's alias Service carries it as a selector only, never as a
# label of its own. A Gateway with no such route gets "-" for the name: the platform exists and cannot be read, which the caller counts
# as unknown (no_authn_route), never as clean. The port is the lowest port of the Gateway's HTTPS or TLS listeners.
def concrete: test("^[^*]+$");
def isauthn($svc): ($svc.metadata.labels["app.kubernetes.io/name"] // "") == $app or ($svc.spec.selector["app.kubernetes.io/name"] // "") == $app;
$g[0].items[]? as $gw
| ($gw.metadata.namespace) as $gns
| ($gw.metadata.name) as $gname
| (([$gw.status.addresses[]?.value] | first) // "") as $addr
| [ $gw.spec.listeners[]? | select(.protocol == "HTTPS" or .protocol == "TLS") ] as $ls
| select(($ls | length) > 0)
| ($ls | map(.port) | min) as $port
| ([ $r[0].items[]? as $rt
     | select(any($rt.spec.parentRefs[]?;
         (.kind // "Gateway") == "Gateway"
         and (.group // "gateway.networking.k8s.io") == "gateway.networking.k8s.io"
         and .name == $gname
         and ((.namespace // $rt.metadata.namespace) == $gns)))
     | select(any($rt.spec.rules[]?.backendRefs[]?;
         (.kind // "Service") == "Service"
         and (.group // "") == ""
         and (. as $b | any($s[0].items[]?; .metadata.name == $b.name and .metadata.namespace == ($b.namespace // $rt.metadata.namespace) and isauthn(.)))))
     | $rt.spec.hostnames[]?
     | select(concrete) ] | sort | first // "") as $name
| [$gns + "/" + $gname, ($port | tostring), (if $name == "" then "-" else $name end), (if $addr == "" then "-" else $addr end)] | @tsv
