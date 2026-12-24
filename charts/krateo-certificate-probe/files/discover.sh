#!/bin/sh
# Lists the Gateways and HTTPRoutes the probe will read, into $WORK_DIR, and says how it went in $WORK_DIR/discover.status
# (ok | failed). It ALWAYS exits 0: the probe container has to run to write its run line, and a pod whose init container failed
# would never run it. A cluster without the Gateway API has no Gateways, which is an answer, not an error: it is told apart by
# reading which groups and kinds the API serves, never by reading an error message. Needs kubectl, jq and grep.
#   KUBECTL   the kubectl command (default kubectl)    WORK_DIR   where to write (default /work)
KUBECTL="${KUBECTL:-kubectl}"
WORK_DIR="${WORK_DIR:-/work}"
rm -f "${WORK_DIR}/discover.status"
# Both files always exist and always parse, so the probe never trips over a missing file: only discover.status says whether
# what they hold is to be believed.
for kind in gateways httproutes services; do printf '{"items":[]}\n' >"${WORK_DIR}/${kind}.json"; done
fail() { echo failed >"${WORK_DIR}/discover.status"; exit 0; }

# Ask the API server what it serves, with two reads of its discovery documents. `kubectl api-resources` is not used: it asks EVERY
# API group and exits non-zero when one unrelated aggregated API is down, which would fail the whole run for no reason of ours.
#   /apis                            the groups; no gateway.networking.k8s.io among them means no Gateways, which is an answer
#   /apis/gateway.networking.k8s.io/<version of the group's preferredVersion>   the kinds that version serves
# An error in either read is a failure, as is a document that does not parse.
groups="$("${KUBECTL}" get --raw /apis)" || fail
version="$(printf '%s' "${groups}" | jq -er '[.groups[]? | select(.name == "gateway.networking.k8s.io") | .preferredVersion.version] | first // ""')" || fail
if [ -n "${version}" ]; then
  served="$("${KUBECTL}" get --raw "/apis/gateway.networking.k8s.io/${version}")" || fail
  served="$(printf '%s' "${served}" | jq -er '[.resources[]?.name] | join("\n")')" || fail
else
  served=""
fi
for kind in gateways httproutes; do
  if printf '%s\n' "${served}" | grep -qx "${kind}"; then
    "${KUBECTL}" get "${kind}.gateway.networking.k8s.io" --all-namespaces -o json >"${WORK_DIR}/${kind}.json" || fail
  else
    echo '{"items":[]}' >"${WORK_DIR}/${kind}.json"
  fi
done
# Only for the check that every platform has a signing key of its own (WITH_SERVICES=1): the Services, cut down to their
# namespace, name, labels and selector (nothing else of a Service is kept), so a route's backend can be told to be an authn.
if [ "${WITH_SERVICES:-0}" = 1 ]; then
  svc="$("${KUBECTL}" get services --all-namespaces -o json)" || fail
  printf '%s' "${svc}" | jq -c '{items: [.items[]? | {metadata: {namespace: .metadata.namespace, name: .metadata.name, labels: (.metadata.labels // {})}, spec: {selector: (.spec.selector // {})}}]}' \
    >"${WORK_DIR}/services.json" || fail
fi
echo ok >"${WORK_DIR}/discover.status"
