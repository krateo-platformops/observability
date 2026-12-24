#!/usr/bin/env python3
"""otel-collector-daemonset 0.1.66: the audit collector waits for the list of pods before it accepts records. Renders the chart with helm template (no cluster, no docker).

Checks:
  1. default: the audit copies' k8sattributes has wait_for_metadata true and wait_for_metadata_timeout 30s, and no node filter (a copy serves every node);
  2. the node agents' k8sattributes has neither wait key, and keeps its node filter (their logs must not depend on the API server);
  3. auditCollector.waitForPods set to another time: that time; set to empty: no wait keys (the render of 0.1.65);
  4. nothing else differs between the audit config with and without the wait, and the agents' config is the same with and without it;
  5. the same with the queue on disk (a StatefulSet): the wait is in its config too;
  6. the schema refuses a zero time and a word that is not a duration.
"""
import copy
import pathlib
import subprocess
import sys

import yaml

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
chart = str(root / "charts/otel-collector-daemonset")
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def render(*sets):
    cmd = ["helm", "template", "x", chart, "-n", "krateo-system", "--set", "auditCollector.enabled=true"]
    for s in sets:
        cmd += ["--set", s]
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def configs(out):
    docs = [d for d in yaml.safe_load_all(out) if d]
    cfgs = {d["metadata"]["name"]: yaml.safe_load(d["data"]["relay"]) for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {})}
    return docs, cfgs


def split(cfgs):
    audit = [n for n in cfgs if n.endswith("-audit")]
    agent = [n for n in cfgs if not n.endswith("-audit")]
    check(len(audit) == 1 and len(agent) == 1, f"one audit config and one agent config: {sorted(cfgs)}")
    return cfgs[audit[0]], cfgs[agent[0]]


def ka(cfg):
    return cfg["processors"]["k8sattributes"]


rc, out, err = render()
check(rc == 0, "the default renders" + ("" if rc == 0 else ": " + err[-300:]))
docs, cfgs = configs(out)
audit, agent = split(cfgs)
check(ka(audit).get("wait_for_metadata") is True, "audit copies: wait_for_metadata is true")
check(ka(audit).get("wait_for_metadata_timeout") == "30s", f"audit copies: wait_for_metadata_timeout is 30s ({ka(audit).get('wait_for_metadata_timeout')!r})")
check("filter" not in ka(audit), "audit copies: no node filter (a copy serves every node)")
check("wait_for_metadata" not in ka(agent) and "wait_for_metadata_timeout" not in ka(agent), "node agents: no wait keys")
check("filter" in ka(agent), f"node agents: the node filter stays ({ka(agent).get('filter')})")

rc, out2, err = render("auditCollector.waitForPods=45s")
check(rc == 0, "waitForPods=45s renders")
_, c2 = configs(out2)
a2, g2 = split(c2)
check(ka(a2).get("wait_for_metadata_timeout") == "45s" and ka(a2).get("wait_for_metadata") is True, "waitForPods=45s: that time")
check(g2 == agent, "waitForPods=45s: the node agents' config is the same")

rc, out3, err = render("auditCollector.waitForPods=")
check(rc == 0, "waitForPods empty renders")
_, c3 = configs(out3)
a3, g3 = split(c3)
check("wait_for_metadata" not in ka(a3) and "wait_for_metadata_timeout" not in ka(a3), "waitForPods empty: no wait keys on the audit copies")
check(g3 == agent, "waitForPods empty: the node agents' config is the same")
rest = copy.deepcopy(audit)
for k in ("wait_for_metadata", "wait_for_metadata_timeout"):
    rest["processors"]["k8sattributes"].pop(k, None)
check(rest == a3, "the audit config differs only by the two wait keys")

rc, out4, err = render("auditCollector.queue.disk.enabled=true")
check(rc == 0, "the queue on disk renders" + ("" if rc == 0 else ": " + err[-300:]))
docs4, c4 = configs(out4)
kinds = sorted(d["kind"] for d in docs4)
check("StatefulSet" in kinds, f"the queue on disk is a StatefulSet ({kinds.count('StatefulSet')} found)")
a4, g4 = split(c4)
check(ka(a4).get("wait_for_metadata") is True and ka(a4).get("wait_for_metadata_timeout") == "30s", "queue on disk: the wait is in the audit config")
check("wait_for_metadata" not in ka(g4), "queue on disk: node agents have no wait keys")

for bad in ("0s", "soon", "30"):
    rc, _, err = render(f"auditCollector.waitForPods={bad}")
    check(rc != 0 and "waitForPods" in err, f"waitForPods={bad} is refused by the schema")

if failures:
    print(f"{len(failures)} failed")
    sys.exit(1)
print("all passed")
