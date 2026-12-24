#!/usr/bin/env python3
"""The docker arguments that make a container run like the chart's Job pod: the user, the read-only root, the dropped capabilities, the memory limit and the
in-memory work folder, all read from the RENDERED CronJob (seal or verify), never typed here.

usage: seal-race-podargs.py CHART-DIR seal|verify      prints one shell-quoted line for `docker run`.
"""
import shlex
import subprocess
import sys

import yaml


def main(chart, kind):
    out = subprocess.run(["helm", "template", "t", chart, "--set", "seal.lagSeconds=0", "--show-only", f"templates/cronjob-{kind}.yaml"], capture_output=True, text=True, check=True).stdout
    cj = next(d for d in yaml.safe_load_all(out) if d and d["metadata"]["name"].endswith(f"-{kind}"))
    pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    c = next(x for x in pod.get("initContainers", []) + pod["containers"] if x["name"] == kind)
    sc = c["securityContext"]
    vols = {v["name"]: v for v in pod["volumes"]}
    args = ["--user", f'{sc["runAsUser"]}:{sc["runAsGroup"]}', "--security-opt", "no-new-privileges"]
    if sc.get("readOnlyRootFilesystem"):
        args.append("--read-only")
    for cap in sc.get("capabilities", {}).get("drop", []):
        args += ["--cap-drop", cap]
    mem = c.get("resources", {}).get("limits", {}).get("memory")
    if mem:
        assert mem.endswith("Mi"), mem
        args += ["--memory", mem[:-2] + "m"]
    for m in c["volumeMounts"]:
        v = vols[m["name"]]
        if "emptyDir" in v:
            e = v["emptyDir"]
            assert e.get("medium") == "Memory" and e["sizeLimit"].endswith("Mi"), e
            args += ["--tmpfs", f'{m["mountPath"]}:rw,size={e["sizeLimit"][:-2]}m,mode=1777']
        elif "configMap" in v:
            assert m["mountPath"] == "/scripts" and m.get("readOnly"), m   # the caller mounts the scripts
        else:
            sys.exit(f"the {kind} container mounts a volume this helper does not know: {m['name']}")
    print(" ".join(shlex.quote(a) for a in args))
    print(" ".join(shlex.quote(a) for a in c["command"]), file=sys.stderr)


main(sys.argv[1], sys.argv[2])
