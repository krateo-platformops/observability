# Which certificates the Gateways serve, and one concrete name to ask each for.
#   jq -r --slurpfile g <gateways.json> --slurpfile r <httproutes.json> -n -f targets.jq
# One tab-separated line per certificate: <namespace>/<gateway> <port> <name> <gateway address>, "-" for an empty name or address.
# A certificate is the listeners of one Gateway on one port that name the same certificateRefs (a host listener and its wildcard
# listener usually share one Secret: one connection). A listener without certificateRefs (TLS passthrough) is its own group.
# The name is the listener's hostname when it is concrete; for a wildcard or absent hostname, the first concrete hostname (sorted)
# of an HTTPRoute attached to that listener that the listener's hostname matches. Empty when there is none.
def concrete: test("^[^*]+$");
def hostmatch($pat; $h):
  if ($pat // "") == "" then true
  elif ($pat | startswith("*.")) then ($h | endswith($pat[1:])) and ($h != $pat[2:])
  else $h == $pat end;
$g[0].items[]? as $gw
| ($gw.metadata.namespace) as $gns
| ($gw.metadata.name) as $gname
| (([$gw.status.addresses[]?.value] | first) // "") as $addr
| [ $gw.spec.listeners[]? | select(.protocol == "HTTPS" or .protocol == "TLS") ] as $ls
| ($ls | group_by([
    .port,
    ([.tls.certificateRefs[]? | "\(.namespace // $gns)/\(.name)"] | sort),
    (if ((.tls.certificateRefs // []) | length) == 0 then .name else "" end)
  ]))[]
| . as $grp
| ($grp[0].port) as $port
| ([ $grp[] as $l
     | if (($l.hostname // "") | concrete) then [$l.hostname]
       else [ $r[0].items[]? as $rt
              | select(any($rt.spec.parentRefs[]?;
                  (.kind // "Gateway") == "Gateway"
                  and (.group // "gateway.networking.k8s.io") == "gateway.networking.k8s.io"
                  and .name == $gname
                  and ((.namespace // $rt.metadata.namespace) == $gns)
                  and ((.sectionName // $l.name) == $l.name)
                  and ((.port // $l.port) == $l.port)))
              | $rt.spec.hostnames[]?
              | select(concrete)
              | select(hostmatch($l.hostname; .)) ]
       end
   ] | add // [] | sort | first // "") as $name
| [$gns + "/" + $gname, ($port | tostring), (if $name == "" then "-" else $name end), (if $addr == "" then "-" else $addr end)] | @tsv
