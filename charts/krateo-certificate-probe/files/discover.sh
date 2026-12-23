#!/bin/sh
# Lists the Gateways and HTTPRoutes the probe will read, into $WORK_DIR, and says how it went in $WORK_DIR/discover.status
# (ok | failed). It ALWAYS exits 0: the probe container has to run to write its run line, and a pod whose init container failed
# would never run it. A cluster without the Gateway API has no Gateways, which is an answer, not an error: it is told apart by
# asking which kinds the API serves, never by reading an error message.
#   KUBECTL   the kubectl command (default kubectl)    WORK_DIR   where to write (default /work)
KUBECTL="${KUBECTL:-kubectl}"
WORK_DIR="${WORK_DIR:-/work}"
rm -f "${WORK_DIR}/discover.status"
# Both files always exist and always parse, so the probe never trips over a missing file: only discover.status says whether
# what they hold is to be believed.
for kind in gateways httproutes; do printf '{"items":[]}\n' >"${WORK_DIR}/${kind}.json"; done
fail() { echo failed >"${WORK_DIR}/discover.status"; exit 0; }

served="$("${KUBECTL}" api-resources --api-group=gateway.networking.k8s.io -o name)" || fail
for kind in gateways httproutes; do
  if printf '%s\n' "${served}" | grep -qx "${kind}.gateway.networking.k8s.io"; then
    "${KUBECTL}" get "${kind}.gateway.networking.k8s.io" --all-namespaces -o json >"${WORK_DIR}/${kind}.json" || fail
  else
    echo '{"items":[]}' >"${WORK_DIR}/${kind}.json"
  fi
done
echo ok >"${WORK_DIR}/discover.status"
