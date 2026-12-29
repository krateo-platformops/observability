#!/usr/bin/env python3
"""What a collector writes while it starts opens no alert, and it has no statement to rewrite.

A collector's own log is a container log like any other: it is stored, and the alerts on container logs read it. The configs of the charts quote what they look for in a
line ("panic: ", "out of memory", ...), so a collector that writes its own statements into its log at the start would open those alerts. The transform processor does that for
every statement whose paths have no context: it adds the context and logs both texts. otel-collector-daemonset renders the long form (templates/_context-prefix.tpl).

Every config of hack/collector_shapes.py, of every collector chart, is started with the image of its chart, and with the collector's own sampling of equal lines switched
off, so that nothing it writes is missing here:
  1. it comes up; no line until then is counted by an alert that reads the text of a line: all alerts of this repository's charts, their rendered conditions, in ClickHouse
     with the chart's table;
  2. otel-collector-daemonset: no line about paths that were modified, in any shape;
  3. the rendered long form is the text that the collector makes of the short one, statement by statement: the same config is started with the short form, and what the
     collector logs is compared with what the chart renders;
  4. CONTROL: with the short form sre-app-panic and sre-app-out-of-memory count the line, in every shape whose statements name their phrases.
Changed for a container without a cluster: no kubelet and no list of Kubernetes objects is read (another receiver stands in, so every pipeline and all its processors are
built), nobody waits for the list of pods, there is no network. What a receiver logs only with a cluster is not seen here. The image of otel-collector-deployment has no
receiver that starts without a cluster: its start is read up to the point where that receiver asks for one, which is after all pipelines are built.
Run: python3 tests/collector-startup-lines-docker.py [repo-root]    Needs docker, helm and openssl. Exit 0 = all passed.
"""
import copy
import datetime as dt
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hack"))
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import chart_schema  # noqa: E402
import ottl_text  # noqa: E402
from collector_shapes import SHAPES, collector_docs, relays  # noqa: E402

spec = importlib.util.spec_from_file_location("jsononly", HERE / "json-only-alerts-docker.py")
jo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jo)  # every alert of the charts, and ClickHouse
da = jo.da

LONG_FORM = "otel-collector-daemonset"
MODIFIED = "paths were modified to include their context prefix"
READY = "Everything is ready"
NO_CLUSTER = "Error: cannot start pipelines: failed to fetch group version details: "  # k8s_cluster, the last to start, asks the API server which kinds it serves
SIGNAL = {"logs": "log_statements", "metrics": "metric_statements", "traces": "trace_statements"}
NEEDS_CLUSTER = ("kubeletstats", "k8sobjects", "k8s_objects")
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


# ------------------------------------------------------------------------------------------------------------------- a start --
def startable(relay):
    """The config with what a container without a cluster needs changed, and the collector's sampling of its own lines off."""
    cfg = copy.deepcopy(relay)
    gone = [r for r in cfg["receivers"] if r.split("/")[0] in NEEDS_CLUSTER]
    for r in gone:
        del cfg["receivers"][r]
    stand_in = next((r for r in cfg["receivers"] if r.split("/")[0] == "k8s_cluster"), None)
    if stand_in is None:
        stand_in = "nop"
        cfg["receivers"]["nop"] = {}
    for p in cfg["service"]["pipelines"].values():
        p["receivers"] = [r for r in p["receivers"] if r not in gone] or [stand_in]
    for name, p in cfg["processors"].items():
        if name.split("/")[0] == "k8sattributes" and "wait_for_metadata" in p:
            p["wait_for_metadata"] = False
    logs = cfg["service"].setdefault("telemetry", {}).setdefault("logs", {})
    logs["sampling"] = {"enabled": False}
    return cfg


class Account:
    """The files a pod finds of its account: a token and a certificate, both made here."""

    def __enter__(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="startup-sa-"))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=made-up", "-keyout", str(self.dir / "key"), "-out", str(self.dir / "ca.crt")],
                       check=True, capture_output=True)
        (self.dir / "key").unlink()
        (self.dir / "token").write_text("not-a-real-token")
        (self.dir / "namespace").write_text("krateo-system")
        os.chmod(self.dir, 0o755)
        for f in self.dir.iterdir():
            os.chmod(f, 0o644)
        return self.dir

    def __exit__(self, *a):
        shutil.rmtree(self.dir, ignore_errors=True)


def folders(cfg):
    """Every folder the config names that has to be there."""
    out = {"/hostfs", "/var/log/pods"}
    for name, e in (cfg.get("extensions") or {}).items():
        if name.split("/")[0] == "file_storage":
            out |= {e["directory"], (e.get("compaction") or {}).get("directory") or e["directory"]}
    return sorted(out)


def start(image, cfg, account, ready=90):
    """-> (the lines the collector wrote until it was ready, whether it came up)"""
    work = pathlib.Path(tempfile.mkdtemp(prefix="startup-"))
    os.chmod(work, 0o755)
    text = yaml.safe_dump(cfg, sort_keys=False)
    (work / "otel.yaml").write_text(text)
    os.chmod(work / "otel.yaml", 0o644)
    env = {n: "127.0.0.1" if n.endswith("_IP") else "tcp://made-up:9000" if n.endswith("_ENDPOINT") else "made-up" for n in re.findall(r"\$\{env:([A-Za-z_][A-Za-z0-9_]*)", text)}
    env.update(KUBERNETES_SERVICE_HOST="10.96.0.1", KUBERNETES_SERVICE_PORT="443", MY_POD_IP="127.0.0.1", K8S_NODE_NAME="made-up", OTEL_K8S_NODE_NAME="made-up")
    args = [x for k, v in env.items() for x in ("-e", f"{k}={v}")] + ["-v", f"{account}:/var/run/secrets/kubernetes.io/serviceaccount:ro", "-v", f"{work / 'otel.yaml'}:/cfg/otel.yaml:ro"]
    for i, f in enumerate(folders(cfg)):
        (work / f"f{i}").mkdir()
        os.chmod(work / f"f{i}", 0o777)
        args += ["-v", f"{work / f'f{i}'}:{f}"]
    name = "startup-lines-" + uuid.uuid4().hex[:8]
    subprocess.run(["docker", "run", "-d", "--name", name, "--network", "none", "--user", "0:0", *args, image, "--config=/cfg/otel.yaml"], check=True, capture_output=True, text=True)
    try:
        end = time.monotonic() + ready
        while True:
            r = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            lines = (r.stdout + r.stderr).splitlines()
            at = next((i for i, x in enumerate(lines) if READY in x), None)
            if at is not None:
                return lines[:at + 1], True
            state = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name], capture_output=True, text=True).stdout.strip()
            if state != "true" or time.monotonic() > end:
                r = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
                return (r.stdout + r.stderr).splitlines(), False
            time.sleep(0.5)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------------------------------------------------------ the lines --
def rewritten(lines):
    """What the collector logged about its statements: one {place: {original, modified}} per group, as sorted texts."""
    out = []
    for x in lines:
        if MODIFIED in x:
            fields = json.loads(x[x.index("\t{") + 1:] if "\t{" in x else x)
            out.append(json.dumps(fields["values"], sort_keys=True))
    return sorted(out)


def expected(short, long):
    """The same from the two forms of the config: every group of a transform processor that is in a pipeline, once for each pipeline; a processor is built for the
    pipeline's signal only, so the groups of another signal are not read there."""
    out = []
    plain = lambda s: s.replace("$$", "$")  # the collector's own way to write a dollar in its config
    for pid, p in long["service"]["pipelines"].items():
        for name in p.get("processors") or []:
            if name.split("/")[0] != "transform":
                continue
            for key in (SIGNAL[pid.split("/")[0]],):
                for a, b in zip(short["processors"][name].get(key) or [], long["processors"][name].get(key) or []):
                    got = {f"[{i}]": {"original": plain(s), "modified": plain(t)} for i, (s, t) in enumerate(zip(a["statements"], b["statements"])) if s != t}
                    if got:
                        out.append(json.dumps(got, sort_keys=True))
    return out


def readers(root):
    """{alert: condition} of every alert that reads the text of a line."""
    every, missing = jo.every_alert(root)
    check(not missing, f"every alert of the charts is rendered ({missing})")
    return {n: a["where"] for n, a in every.items() if re.search(r"\bBody\b", a.get("where") or "") and a.get("thresholdType") != "below"}


def counted(db, wheres, lines, service):
    """{alert: the lines it counts}"""
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    rows = [da.log_row(now, x, service) for x in lines]
    for r in rows:
        r["ResourceAttributes"]["k8s.container.name"] = "opentelemetry-collector"
    db.load(rows)
    stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
    if stored != len(rows):
        raise SystemExit(f"FAIL {len(rows)} rows were sent and {stored} are stored")
    out = {}
    for name, where in wheres.items():
        got = [json.loads(x)["Body"] for x in da.ch(db.port, f"SELECT Body FROM otel_logs WHERE ({where}) FORMAT JSONEachRow").splitlines() if x.strip()]
        if got:
            out[name] = got
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    check(ottl_text.self_test() == 0, "hack/ottl_text.py: its own test")
    wheres = readers(root)
    check(len(wheres) >= 40 and {jo.PANIC, jo.OOM} <= set(wheres), f"{len(wheres)} alerts read the text of a line")
    started, controls, phrases = 0, 0, 0
    with Account() as account, da.DB(root) as db:
        step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r", non_replicated_deduplication_window = [0-9]+", "", step).rstrip().rstrip(";"))  # equal rows are loaded again and must be stored again
        for chart, shape, args, _ in SHAPES:
            docs = collector_docs(root, chart, args)
            image = {c["image"] for d in docs if d["kind"] in ("DaemonSet", "Deployment", "StatefulSet") for c in d["spec"]["template"]["spec"]["containers"]}
            configs = relays(docs, as_rendered=True)
            check(len(image) == 1 and configs, f"{chart} [{shape}]: one image, {len(configs)} config(s)")
            for name, relay in configs.items():
                at = f"{chart} [{shape}] {name}"
                lines, up = start(sorted(image)[0], startable(relay), account)
                started += 1
                if not up and chart == "otel-collector-deployment" and any(x.startswith(NO_CLUSTER) for x in lines[-4:]):
                    up = True
                    print(f"     {at}: started up to the receiver that needs a cluster")
                check(up, f"1. {at}: it comes up ({len(lines)} lines{'' if up else ': ' + ' | '.join(lines[-4:])[-900:]})")
                got = counted(db, wheres, lines, chart)
                check(not got, f"1. {at}: no alert counts one of the {len(lines)} lines ({ {a: x[0][:300] for a, x in got.items()} })")
                own = rewritten(lines)
                if chart != LONG_FORM:
                    print(f"     {at}: {len(own)} lines about modified paths")
                    continue
                check(not own, f"2. {at}: no line about modified paths ({len(own)}: {own[:1]})"[:900])
                short = ottl_text.short(relay)
                check(short != relay and ottl_text.full(short) == relay, f"3. {at}: every statement is rendered in its long form")
                lines, up = start(sorted(image)[0], startable(short), account)
                controls += 1
                made, want = rewritten(lines), expected(startable(short), startable(relay))
                differ = sorted(set(made) ^ set(want))
                check(up and made and not differ, f"3. {at}: the long form is the collector's own ({len(made)} lines, {len(set(made))} different ones; {[x[:400] for x in differ[:2]]})")
                got = counted(db, wheres, lines, chart)
                if any("panic: " in x for x in want):
                    phrases += 1
                    check({jo.PANIC, jo.OOM} <= set(got) and all(MODIFIED in x for a in (jo.PANIC, jo.OOM) for x in got[a]), f"4. CONTROL {at}: with the short form alerts count the line ({sorted(got)})")
                else:
                    print(f"     {at}: its statements name no phrase of the two alerts; counted with the short form: {sorted(got)}")
    check(started >= 12 and controls >= 7 and phrases >= 4, f"{started} configs were started, {controls} of them in the short form as well, {phrases} of those name the phrases")
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
