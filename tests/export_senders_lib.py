"""Shared helpers of the export-copy tests: tests/export-senders-render.py (no containers),
tests/export-senders-isolation-docker.py and tests/export-senders-routing-docker.py.

  render_chart(root, chart, values)      helm template -> (relay config dict, image, rendered documents)
  reduce_config(relay, pipelines, ...)   the rendered config cut down to the pipelines under test and the changes a
                                         container without an API server needs (k8sattributes out, host scrapers out,
                                         kubernetes discovery replaced by file_sd); nothing else is touched
  Net / containers / ClickHouse / OTLP helpers for the docker tests
No third-party import but PyYAML. Nothing here prints a credential.
"""
import copy
import json
import os
import pathlib
import re
import secrets
import sys
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import yaml

from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)

CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (tests/clickhouse-image-pin.py)
PY_IMAGE = "python:3.12-alpine"
# What the chart's ClickHouse exporters dial, and what the collector's own env names. Kept verbatim: the test gives the
# ClickHouse container this DNS name as a network alias instead of editing the rendered config.
CH_HOST = "krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc"
EXPORT_HOST = "krateo-otel-export.krateo-system.svc"
RELEASE, NAMESPACE = "exp", "krateo-system"


def sh(*args, check=True, **kw):
    return subprocess.run([str(a) for a in args], check=check, capture_output=True, text=True, **kw)


# ----------------------------------------------------------------------------------------------- render --
def render_chart(root, chart, values=None, extra=()):
    """helm template of charts/<chart>; returns (relay dict, image, documents)."""
    chart_dir = pathlib.Path(root) / "charts" / chart
    require_vendored(str(chart_dir))
    tmp = None
    args = ["helm", "template", RELEASE, str(chart_dir), "-n", NAMESPACE, *extra]
    if values:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        yaml.safe_dump(values, tmp)
        tmp.close()
        args += ["-f", tmp.name]
    try:
        out = sh(*args).stdout
    finally:
        if tmp:
            os.unlink(tmp.name)
    docs = [d for d in yaml.safe_load_all(out) if d]
    return relay_of(docs), image_of(docs), docs


def relay_of(docs, name_part=None):
    for d in docs:
        if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}) and (name_part is None or name_part in d["metadata"]["name"]):
            return ottl_text.load(d["data"]["relay"])
    raise SystemExit("no collector ConfigMap in the render")


def image_of(docs):
    for d in docs:
        if d["kind"] in ("DaemonSet", "Deployment", "StatefulSet"):
            return d["spec"]["template"]["spec"]["containers"][0]["image"]
    raise SystemExit("no workload in the render")


# The OTLP/gRPC exporter's type name, per chart: the contrib 0.167.0 image of the daemonset and the tail sampler lists it as
# `otlp_grpc` (`otlp` is a deprecated alias there that the components gate does not match); the Krateo collector of the
# deployment chart (core v0.118.0 and its successors built on it) still calls it `otlp`.
EXPORTER_TYPE = {"otel-collector-daemonset": "otlp_grpc", "otel-collector-tailsampling": "otlp_grpc", "otel-collector-deployment": "otlp"}


def export_id(chart, audit=False):
    """The id of the export exporter the chart renders: <type>/export, or <type>/export-audit."""
    return EXPORTER_TYPE[chart] + "/export" + ("-audit" if audit else "")


# The settings of the export exporter (otel-collector-daemonset 0.1.74, -tailsampling 0.1.33, -deployment 0.3.42): the copy is repeated briefly,
# from a small queue of its own that refuses when it is full. The deployment chart's image (core v0.118.0) can only count batches.
EXPORT_BATCH = "batch/export"  # the batch step of the copy's own pipelines
EXPORT_RETRY = {"enabled": True, "initial_interval": "1s", "max_interval": "5s", "max_elapsed_time": "120s"}
EXPORT_QUEUE = {"enabled": True, "num_consumers": 2, "sizer": "bytes", "queue_size": 4194304, "block_on_overflow": False,
                "batch": {"sizer": "bytes", "min_size": 0, "max_size": 3145728, "flush_timeout": "1s"}}
EXPORT_QUEUE_BATCHES = {"enabled": True, "num_consumers": 2, "queue_size": 24}


def export_exporter(chart, endpoint):
    """The export exporter as the chart must render it."""
    return {"endpoint": endpoint, "tls": {"insecure": True}, "timeout": "5s", "retry_on_failure": EXPORT_RETRY,
            "sending_queue": EXPORT_QUEUE_BATCHES if chart == "otel-collector-deployment" else EXPORT_QUEUE}


def export_values(endpoint=EXPORT_HOST + ":4317", audit=EXPORT_HOST + ":4319"):
    ec = {"endpoint": endpoint}
    if audit:
        ec["auditEndpoint"] = audit
    return {"opentelemetry-collector": {"config": {"exportCollector": ec}}}


# ------------------------------------------------------------------------------------- config reduction --
def export_route(cfg, pipeline):
    """How the export copy leaves `pipeline` in a (reduced or rendered) config: ("direct", exporter) when the pipeline itself names an export
    exporter, ("shield", exporter, reader_pipeline, reader_processors) when it names a forward/export-* connector whose reader pipeline
    holds the export exporter, None when there is no copy. A pipeline without a batch processor of its own (the ClickHouse exporters batch)
    sends the copy through its own shield pipeline, so a refusal of the export reaches the receiver only if that pipeline loses its batch."""
    pipes = cfg["service"]["pipelines"]
    ex = pipes[pipeline]["exporters"]
    direct = [e for e in ex if e.startswith(("otlp/export", "otlp_grpc/export"))]
    if direct:
        return ("direct", direct[0])
    for c in ex:
        if c.startswith("forward/export-"):
            for n, q in pipes.items():
                if q["receivers"] == [c]:
                    e = [x for x in q["exporters"] if x.startswith(("otlp/export", "otlp_grpc/export"))]
                    if e:
                        return ("shield", e[0], n, list(q.get("processors", [])))
    return None


def reduce_config(relay, pipelines, *, file_sd=None, batch=None, keep_filelog_storage=False, no_batch=()):
    """The rendered config, cut to `pipelines`, changed only where a container needs it.

    - processor k8sattributes is left out of every pipeline (it needs the API server);
    - receivers hostmetrics and kubeletstats are left out of the pipelines that name them (they read the node);
    - filelog loses `storage` (no file_storage extension here); extensions are all dropped;
    - a prometheus receiver's kubernetes_sd_configs become file_sd_configs (file_sd: a dict of receiver name -> scrape interval), its relabel and metric_relabel rules untouched
      (the target file is /cfg/targets-<receiver name, / as ->.json);
    - batch: a dict replacing the settings of `batch` and `batch/export` (the stress variant); None keeps the rendered ones;
    - no_batch: pipelines whose batch step is taken out (the falsifier run only: it shows what batch protects).
    Anything else, the exporters included, is exactly as rendered.
    """
    cfg = copy.deepcopy(relay)
    pipes = {}
    # A pipeline whose export copy goes through a forward connector (it has no batch processor of its own: the ClickHouse exporter batches) brings
    # the pipeline that reads the connector along, so the cut config is whole; no_batch on the pipeline then takes the batch out of that one.
    pipelines = list(pipelines)
    shield_of = {}
    for name in list(pipelines):
        for e in cfg["service"]["pipelines"].get(name, {}).get("exporters", []):
            if e.startswith("forward/export-"):
                reader = [n for n, q in cfg["service"]["pipelines"].items() if q["receivers"] == [e]]
                if reader and reader[0] not in pipelines:
                    pipelines.append(reader[0])
                    shield_of[name] = reader[0]
    no_batch = set(no_batch) | {shield_of[n] for n in no_batch if n in shield_of}
    for name in pipelines:
        if name not in cfg["service"]["pipelines"]:
            raise SystemExit(f"rendered config has no pipeline {name}")
        p = copy.deepcopy(cfg["service"]["pipelines"][name])
        p["processors"] = [x for x in p.get("processors", []) if x != "k8sattributes"]
        p["receivers"] = [r for r in p["receivers"] if r not in ("hostmetrics", "kubeletstats")]
        if name in no_batch:
            p["processors"] = [x for x in p["processors"] if x not in ("batch", EXPORT_BATCH)]
        if not p["receivers"]:
            raise SystemExit(f"pipeline {name} has no receiver left: leave it out of the list")
        pipes[name] = p
    used = {k: set() for k in ("receivers", "processors", "exporters", "connectors")}
    for p in pipes.values():
        for kind in ("receivers", "processors", "exporters"):
            for c in p.get(kind, []):
                used["connectors" if c in cfg.get("connectors", {}) else kind].add(c)
    out = {
        "receivers": {k: v for k, v in cfg["receivers"].items() if k in used["receivers"]},
        "processors": {k: v for k, v in cfg["processors"].items() if k in used["processors"]},
        "exporters": {k: v for k, v in cfg["exporters"].items() if k in used["exporters"]},
        "connectors": {k: v for k, v in cfg.get("connectors", {}).items() if k in used["connectors"]},
        "service": {"pipelines": pipes, "telemetry": cfg["service"].get("telemetry", {})},
    }
    if not out["connectors"]:
        del out["connectors"]
    fl = out["receivers"].get("filelog")
    if fl is not None and not keep_filelog_storage:
        fl.pop("storage", None)
    for rname, interval in (file_sd or {}).items():
        job = out["receivers"][rname]["config"]["scrape_configs"][0]
        job.pop("kubernetes_sd_configs", None)
        job["file_sd_configs"] = [{"files": [f"/cfg/targets-{rname.replace('/', '-')}.json"]}]
        job["scrape_interval"] = interval
    for name in ("batch", EXPORT_BATCH):
        if batch is not None and name in out["processors"]:
            out["processors"][name] = dict(batch)
    return out


# ------------------------------------------------------------------------------------------- docker bits --
class Rig:
    """One docker network and the containers on it; everything is removed on exit."""

    def __init__(self, prefix):
        self.id = prefix + "-" + uuid.uuid4().hex[:8]
        self.net = self.id
        self.containers = []
        self.dirs = []

    def __enter__(self):
        sh("docker", "network", "create", self.net)
        return self

    def __exit__(self, *exc):
        for c in reversed(self.containers):
            sh("docker", "rm", "-f", c, check=False)
        sh("docker", "network", "rm", self.net, check=False)
        for d in self.dirs:
            subprocess.run(["rm", "-rf", str(d)], check=False)

    def tmpdir(self, world_writable=False):
        d = pathlib.Path(tempfile.mkdtemp(prefix=self.id + "-"))
        os.chmod(d, 0o777 if world_writable else 0o755)
        self.dirs.append(d)
        return d

    def run(self, name, image, *args, alias=None, ports=(), env=None, mounts=(), user=None, extra=()):
        """docker run -d on the network; returns the container name."""
        full = f"{self.id}-{name}"
        cmd = ["docker", "run", "-d", "--name", full, "--network", self.net]
        if alias:
            cmd += ["--network-alias", alias]
        for p in ports:
            cmd += ["-p", f"127.0.0.1::{p}"]
        for k, v in (env or {}).items():
            cmd += ["-e", f"{k}={v}"]
        for m in mounts:
            cmd += ["-v", m]
        if user:
            cmd += ["--user", user]
        cmd += list(extra) + [image, *args]
        sh(*cmd)
        self.containers.append(full)
        return full

    def host_port(self, container, port):
        out = sh("docker", "port", container, str(port)).stdout.split()[0]
        return int(out.rsplit(":", 1)[1])

    def stop(self, container):
        sh("docker", "stop", "-t", "2", container, check=False)

    def logs(self, container, tail=None):
        a = ["docker", "logs"] + (["--tail", str(tail)] if tail else []) + [container]
        r = subprocess.run(a, capture_output=True, text=True)
        return r.stdout + r.stderr


def wait_until(fn, what, timeout=120, every=0.5):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001 - polling
            last = e
        time.sleep(every)
    raise SystemExit(f"timed out waiting for {what}" + (f" ({last})" if last else ""))


class ClickHouse:
    """A ClickHouse the collector's own exporters write to, under a random user and password made here."""

    def __init__(self, rig):
        self.user = "otel_writer"
        self.password = secrets.token_hex(12)
        self.container = rig.run("ch", CH_IMAGE, alias=CH_HOST,
                                 env={"CLICKHOUSE_USER": self.user, "CLICKHOUSE_PASSWORD": self.password,
                                      "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT": "1"},
                                 extra=["--ulimit", "nofile=262144:262144"])
        wait_until(lambda: self.q("SELECT 1") == "1", "ClickHouse", 120)

    def q(self, sql):
        r = sh("docker", "exec", self.container, "clickhouse-client", "--user", self.user, "--password", self.password,
               "-q", sql, "--format", "TSV", check=False)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[:300])
        return r.stdout.strip()

    def make_tables(self, root):
        """The collector tables, from the chart's own schema Job (the collector charts create none, 0.1.64). Raises when the script fails."""
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
        import chart_schema
        rc, log = chart_schema.make_tables(self.container, root, self.user, self.password)
        if rc != 0:
            raise RuntimeError("the schema Job's script failed: " + log[-300:])

    def tables(self):
        return set(self.q("SELECT name FROM system.tables WHERE database = 'default'").split())

    def env(self):
        """The env the chart's exporters read (extraEnvs CH_USERNAME, CH_PASSWORD)."""
        return {"CH_USERNAME": self.user, "CH_PASSWORD": self.password}


def collector_env(ch):
    """The env a node agent has in its pod: MY_POD_IP (here 0.0.0.0, so the receivers and the telemetry listen on the
    container's interface), the ClickHouse credentials and the names the collector's own telemetry resource reads."""
    e = {"MY_POD_IP": "0.0.0.0", "K8S_NODE_NAME": "node-a", "K8S_NODE_IP": "10.0.0.1", "OTEL_K8S_NAMESPACE": NAMESPACE, "OTEL_K8S_NODE_IP": "10.0.0.1",
         "OTEL_K8S_NODE_NAME": "node-a", "OTEL_K8S_POD_IP": "10.0.0.2", "OTEL_K8S_POD_NAME": "agent-0"}
    if ch is not None:
        e.update(ch.env())
    return e


# ---------------------------------------------------------------------------------------------- OTLP/JSON --
def sv(v):
    return {"stringValue": v}


def kv(k, v):
    return {"key": k, "value": sv(v)}


def now_ns():
    return str(time.time_ns())


def log_req(service, scope, records, resource_attrs=()):
    return {"resourceLogs": [{"resource": {"attributes": [kv("service.name", service), *resource_attrs]},
                              "scopeLogs": [{"scope": {"name": scope}, "logRecords": records}]}]}


def audit_lr(tid):
    return {"timeUnixNano": now_ns(), "observedTimeUnixNano": now_ns(), "severityNumber": 9, "severityText": "INFO",
            "body": sv("helm.upgrade composition"), "eventName": "audit",
            "attributes": [kv("t", tid), kv("event.name", "audit"), kv("schema.version", "1"),
                           kv("krateo.audit.action", "helm.upgrade"), kv("krateo.audit.outcome", "success")]}


def gateway_fixture(root):
    """The real gateway access-log fixture: [(resource, scope, logRecord)], one per line (a refused hop, two acting hops)."""
    out = []
    for line in (pathlib.Path(root) / "tests/fixtures/gateway-access-log.otlp.jsonl").read_text().splitlines():
        if line.strip():
            rl = json.loads(line)["resourceLogs"][0]
            sl = rl["scopeLogs"][0]
            out.append((rl["resource"], sl["scope"], sl["logRecords"][0]))
    if len(out) != 3:
        raise SystemExit("the gateway fixture changed: the test expects its three records")
    return out


def gateway_lr(base_lr, tid):
    lr = copy.deepcopy(base_lr)
    lr["attributes"] = [a for a in lr["attributes"] if a["key"] != "t"] + [kv("t", tid)]
    # The fixture's timestamps are old, and the tables carry a 168h TTL: ClickHouse drops a row that is already expired when
    # it is inserted. A record the test means to find has to be dated now.
    lr["timeUnixNano"] = lr["observedTimeUnixNano"] = now_ns()
    return lr


def gauge_req(name, value, attrs=(), resource_attrs=()):
    return {"resourceMetrics": [{"resource": {"attributes": [kv("service.name", "export-test"), *resource_attrs]},
                                 "scopeMetrics": [{"scope": {"name": "export.test"}, "metrics": [
                                     {"name": name, "gauge": {"dataPoints": [
                                         {"timeUnixNano": now_ns(), "asDouble": float(value), "attributes": list(attrs)}]}}]}]}]}


def post(port, path, body, timeout=10):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
                               headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        resp.read()
        return resp.status


def port_open(port):
    s = socket.socket()
    s.settimeout(1)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def telemetry(port):
    """The collector's own metrics (Prometheus text) as [(name, {labels}, value)]."""
    text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=10).read().decode()
    rows = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        head, _, val = line.rpartition(" ")
        name, _, lab = head.partition("{")
        labels = {}
        for part in lab.rstrip("}").split('",'):
            if "=" in part:
                k, _, v = part.partition("=")
                labels[k.strip()] = v.strip().strip('"')
        try:
            rows.append((name, labels, float(val)))
        except ValueError:
            pass
    return rows


# ------------------------------------------------------------------------------- pushed identity (0.1.54) --
IDENTITY_PROCESSORS = ("transform/identity-claim", "transform/identity-verify", "transform/identity-strip")


def undo_pushed_identity(relay):
    """The node agent's config with this revision's pushed-identity change undone: the three transform processors out of the
    config and every pipeline, and metrics/otlp folded back into `metrics` (receivers hostmetrics, kubeletstats, otlp). What is
    left must equal the config of a revision that does not have the change, which is how the tests declare the intended diff
    and still catch any other."""
    cfg = copy.deepcopy(relay)
    for name in IDENTITY_PROCESSORS:
        cfg["processors"].pop(name, None)
    pipes = cfg["service"]["pipelines"]
    for p in pipes.values():
        p["processors"] = [x for x in p.get("processors", []) if x not in IDENTITY_PROCESSORS]
    if "metrics/otlp" in pipes:
        o = pipes.pop("metrics/otlp")
        if "metrics" in pipes:
            pipes["metrics"]["receivers"] = pipes["metrics"]["receivers"] + ["otlp"]
        else:
            pipes["metrics"] = o
    return cfg


def undo_url_masking(relay, statements=True, controller_job=True):
    """The node agent's config with 0.1.57's masking of credentials in URLs undone: the log, span and span-event statements of the
    `transform` processor that write <REDACTED> (the userinfo and credential-named query parameter patterns) are removed, and
    nothing else is touched. What is left must equal the config of a revision without the change."""
    cfg = copy.deepcopy(relay)
    # 0.1.58 rides with it: the scrape job of the agentgateway controller (the gateway's server-span statements write <REDACTED> and go with the rest)
    rec = (cfg.get("receivers") or {}).get("prometheus/agentgateway") if controller_job else None
    if rec:
        rec["config"]["scrape_configs"] = [j for j in rec["config"]["scrape_configs"] if j.get("job_name") != "agentgateway-controller"]
    if controller_job:  # and the gateway's server-span statements of 0.1.58
        for name in ("transform", "transform/definitions"):
            tr = (cfg.get("processors") or {}).get(name)
            for block in (tr or {}).get("trace_statements") or []:
                block["statements"] = [x for x in block.get("statements", []) if "SPAN_KIND_SERVER" not in x]
    # `transform/definitions` is the deployment collector's second one (0.3.33 gives it the same statements)
    for name in ("transform", "transform/definitions") if statements else ():
        tr = (cfg.get("processors") or {}).get(name)
        if tr:
            for key in ("log_statements", "trace_statements"):
                for block in tr.get(key) or []:
                    block["statements"] = [x for x in block.get("statements", []) if "<REDACTED>" not in x]
    return undo_address_minimisation(cfg)


NINE_ACTIONS = ("authn.delegate", "token.exchange", "authn.session.end", "authn.session.unblock", "authn.username.reserve", "authn.username.release",
                "group.create", "group.describe", "group.delete")


def undo_error_full(relay):
    """0.1.61 (otel-collector-daemonset): the declared change of that release, undone; nothing else is touched. The built-in log statement
    groups of `transform` that handle the field error_full, and the nine more names in the default of audit.exactAddress.actions."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for name in ("transform", "transform/definitions"):
        tr = procs.get(name)
        if tr and tr.get("log_statements"):
            tr["log_statements"] = [b for b in tr["log_statements"] if not any("error_full" in x for x in list(b.get("statements", [])) + list(b.get("conditions", [])))]
    for block in (procs.get("transform/address-minimise-audit") or {}).get("log_statements") or []:
        block["statements"] = [x for x in block.get("statements", []) if not any(f'"{n}"' in x for n in NINE_ACTIONS)]
    return cfg


def undo_address_form(relay):
    """0.1.62: the statements that shorten an address are written in a smaller form with the same output (proved through the real collector
    by tests/address-equality-docker.py, which is where the form is compared). Here both sides lose the processors, so every other line still shows."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for name in [n for n in procs if n.startswith("transform/address-minimise")]:
        del procs[name]
    for pipe in ((cfg.get("service") or {}).get("pipelines") or {}).values():
        pipe["processors"] = [x for x in pipe.get("processors", []) if not x.startswith("transform/address-minimise")]
    # also 0.1.62: the clickhouse exporters' ttl default is 17568h (732 days), it was 17520h
    for ex in (cfg.get("exporters") or {}).values():
        if isinstance(ex, dict) and ex.get("ttl") == "17568h":
            ex["ttl"] = "17520h"
    return cfg


def undo_address_minimisation(relay):
    """0.1.59: the processors that shorten a visitor's address (and their place in the pipelines), and the gateway audit's
    preference for raw_peer_address, are the declared change of that release. Undone; nothing else is touched."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for name in [n for n in procs if n.startswith("transform/address-minimise")]:
        del procs[name]
    for pipe in ((cfg.get("service") or {}).get("pipelines") or {}).values():
        pipe["processors"] = [x for x in pipe.get("processors", []) if not x.startswith("transform/address-minimise")]
    for block in (procs.get("transform/gateway-audit") or {}).get("log_statements") or []:
        block["statements"] = [x for x in block.get("statements", []) if "raw_peer_address" not in x]
    return cfg


# 0.1.63 (otel-collector-daemonset): the declared change of that release, undone; nothing else is touched. The agent-content families
# a current GenAI library writes (more keys in the sweep of spans and span events, the OLD form of that sweep put back), the sweep of
# the same families on foreign OTLP logs (one whole statement group), the failure text of a model or tool call (the statements that
# set cache["lbl"] and write status.message from it), and the deletion of exception.message / exception.stacktrace / error.message on
# such spans and their events.
GENAI_MORE = r"|tool_calls|tool\\.definitions|tool\\.call\\.(arguments|result)|retrieval\\.(query\\.text|documents)"
AGENT_FAMILIES = r'delete_matching_keys(attributes, "^(mcp\\.request\\.argument\\.|traceloop\\.entity\\.(input|output)($|\\.)|llm\\.(prompts|completions)($|\\.))")'
FAILURE_TEXT_KEYS = ('delete_key(attributes, "exception.message") where (', 'delete_key(attributes, "exception.stacktrace") where (',
                     'delete_key(attributes, "error.message") where (')


def undo_agent_content(relay):
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for name in ("transform", "transform/definitions"):
        tr = procs.get(name)
        if not tr:
            continue
        if tr.get("log_statements"):
            tr["log_statements"] = [b for b in tr["log_statements"] if not any('attributes["gateway"] == nil' in c for c in b.get("conditions", []))]
        for block in tr.get("trace_statements") or []:
            kept = []
            for x in block.get("statements", []):
                if x == AGENT_FAMILIES or 'cache["lbl"]' in x or x.startswith(FAILURE_TEXT_KEYS):
                    continue
                kept.append(x.replace(GENAI_MORE, ""))
            block["statements"] = kept
    return cfg


OLD_ROLES = 'set(attributes["user.roles"], Split(attributes["team"], ",")) where attributes["team"] != nil and attributes["team"] != ""'
NEW_ROLES = 'set(attributes["user.roles"], Split(attributes["team"], ",")) where cache["groups_mode"] == nil and attributes["team"] != nil and attributes["team"] != ""'
LOOP_SPAN = 'name == "krateo.widget.read.loop"'
SELF_PROCESSORS = ("filter/self-audit", "filter/self-loss", "filter/self-queue", "transform/self-audit", "transform/self-loss", "batch/self",
                   "metricsgeneration/volume-used", "metricsgeneration/volume-used-percent", "filter/volume-used-intermediate")


def undo_collector_statistics(relay):
    """0.1.60 (otel-collector-daemonset, gateway, tailsampling): the declared change of that release, undone; nothing else is touched.
    The collector's own statistics (the loopback receiver otlp/self, its three pipelines and processors, the SDK's periodic reader), the
    per-claim volume percent (three processors and their place in the metrics pipeline), the SLO filter's condition on the portal's
    stopped request loop, and user.roles read from `groups` (the old single `team` split put back)."""
    cfg = copy.deepcopy(relay)
    (cfg.get("receivers") or {}).pop("otlp/self", None)
    procs = cfg.get("processors") or {}
    for name in SELF_PROCESSORS:
        procs.pop(name, None)
    pipes = (cfg.get("service") or {}).get("pipelines") or {}
    for name in [n for n in pipes if n.startswith("metrics/self-")]:
        del pipes[name]
    for pipe in pipes.values():
        pipe["processors"] = [x for x in pipe.get("processors", []) if x not in SELF_PROCESSORS]
    metrics = (((cfg.get("service") or {}).get("telemetry") or {}).get("metrics") or {})
    if "readers" in metrics:
        metrics["readers"] = [r for r in metrics["readers"]
                              if "127.0.0.1:4327" not in str((((r.get("periodic") or {}).get("exporter") or {}).get("otlp") or {}).get("endpoint", ""))]
    for conf in procs.values():
        if not isinstance(conf, dict):
            continue
        for key, val in list(conf.items()):
            if isinstance(val, dict):
                for k2, v2 in list(val.items()):
                    if isinstance(v2, list) and LOOP_SPAN in v2:
                        val[k2] = [x for x in v2 if x != LOOP_SPAN]
                    elif isinstance(v2, dict):
                        for k3, v3 in list(v2.items()):
                            if isinstance(v3, list) and LOOP_SPAN in v3:
                                v2[k3] = [x for x in v3 if x != LOOP_SPAN]
            elif isinstance(val, list):
                for block in val:
                    if isinstance(block, dict) and isinstance(block.get("statements"), list):
                        out = []
                        for x in block["statements"]:
                            if 'cache["gjson"]' in x or 'cache["groups_mode"], ' in x or x.startswith('set(attributes["user.roles"], ParseJSON('):
                                continue
                            out.append(OLD_ROLES if x == NEW_ROLES else x)
                        block["statements"] = out
    return cfg


def undo_exporter_batching(relay):
    """0.1.64 (otel-collector-daemonset), 0.1.29 (tailsampling): the ClickHouse exporters batch (sending_queue.batch) and no batch processor
    stands in front of them. Undone: the processor goes back at the end of every pipeline that is fed by a receiver (not a connector) and writes
    ClickHouse, the exporters' queue blocks again and loses its batch, and the limits that bound one request (the OTLP receivers', the recombine's)
    go away. Nothing else is touched."""
    cfg = copy.deepcopy(relay)
    conns = set((cfg.get("connectors") or {}).keys())
    ch = {n for n in (cfg.get("exporters") or {}) if n == "clickhouse" or n.startswith("clickhouse/")}
    for pipe in ((cfg.get("service") or {}).get("pipelines") or {}).values():
        procs = pipe.get("processors", [])
        if any(e in ch for e in pipe.get("exporters", [])) and not all(r in conns for r in pipe.get("receivers", [])) \
                and "batch" not in procs and "batch/self" not in procs and procs:
            pipe["processors"] = procs + ["batch"]
    for proto in (((cfg.get("receivers") or {}).get("otlp") or {}).get("protocols") or {}).values():
        for k in ("max_recv_msg_size_mib", "max_request_body_size"):
            proto.pop(k, None)
    for op in (((cfg.get("receivers") or {}).get("filelog") or {}).get("operators") or []):
        if op.get("type") == "recombine":
            op.pop("max_log_size", None)
    for name, ex in (cfg.get("exporters") or {}).items():
        q = ex.get("sending_queue") if isinstance(ex, dict) and (name == "clickhouse" or name.startswith("clickhouse/")) else None
        if isinstance(q, dict) and "batch" in q:
            q.pop("batch")
            q["block_on_overflow"] = True
    return cfg


def undo_start_without_clickhouse(relay):
    """0.1.64 (otel-collector-daemonset), 0.3.36 (deployment), 0.1.29 (tailsampling): the collectors start without ClickHouse. Applied to BOTH
    sides, so a base that has the change loses the same lines: every ClickHouse exporter loses create_schema, ttl, the retry's max_elapsed_time and
    the sending_queue, the memory limiter loses check_interval, and the processor transform/event-name leaves the config and the pipelines."""
    cfg = copy.deepcopy(relay)
    for name, ex in (cfg.get("exporters") or {}).items():
        if isinstance(ex, dict) and (name == "clickhouse" or name.startswith("clickhouse/")):
            for k in ("create_schema", "ttl", "sending_queue"):
                ex.pop(k, None)
            (ex.get("retry_on_failure") or {}).pop("max_elapsed_time", None)
    ((cfg.get("processors") or {}).get("memory_limiter") or {}).pop("check_interval", None)
    (cfg.get("processors") or {}).pop("transform/event-name", None)
    ((cfg.get("receivers") or {}).get("filelog") or {}).get("retry_on_failure", {}).pop("max_elapsed_time", None)
    for pipe in ((cfg.get("service") or {}).get("pipelines") or {}).values():
        pipe["processors"] = [x for x in pipe.get("processors", []) if x != "transform/event-name"]
    cfg = undo_exporter_batching(cfg)
    return cfg


A2A_NEW = ' and (attributes["a2a.method"] == nil or attributes["a2a.method"] == "")'
A2A_OLD = ' and attributes["a2a.method"] == nil'


def undo_a2a_empty_method(relay):
    """0.1.64 (otel-collector-daemonset), the gateway audit projection: an a2a request with an EMPTY a2a.method is excluded like one with none.
    Applied to BOTH sides, so a base that has the change loses nothing. It puts back exactly that one condition, as text, wherever it stands; any
    other difference stays a difference (tests/export-senders-render.py holds the controls)."""
    def walk(x):
        if isinstance(x, str):
            return x.replace(A2A_NEW, A2A_OLD)
        if isinstance(x, list):
            return [walk(i) for i in x]
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        return x
    return walk(relay)


RIGHTS_DELETE = r'delete_matching_keys(attributes, "^krateo\\.audit\\.(access\\.(recipients|recipients_before|role_name)|'  # the statement's own text: two backslashes before each dot


def undo_audit_release_3_1_203(relay):
    """0.1.65 (otel-collector-daemonset), three changes of that release, applied to BOTH sides so a base that has them loses nothing:
    (1) the keys for changes to role bindings and roles are deleted from records that are not audit records (one block of the shared log
    `transform`: the block whose statement starts with RIGHTS_DELETE); (2) the `source_ips` marker for a gateway audit record whose forwarded
    chain was left out (every statement that names source_xff_omitted); (3) refused requests: the SDK's level and views, the processors
    filter/self-refused-* and transform/self-refused-*, and the pipeline metrics/self-refused. Nothing else is touched."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for name in [n for n in procs if n.startswith(("filter/self-refused-", "transform/self-refused-"))]:
        del procs[name]
    for conf in procs.values():
        if not isinstance(conf, dict):
            continue
        for key in ("log_statements", "metric_statements"):
            blocks = conf.get(key)
            if not isinstance(blocks, list):
                continue
            kept = []
            for block in blocks:
                if isinstance(block, dict) and isinstance(block.get("statements"), list):
                    if any(isinstance(x, str) and x.startswith(RIGHTS_DELETE) for x in block["statements"]):
                        continue
                    block["statements"] = [x for x in block["statements"] if not (isinstance(x, str) and "source_xff_omitted" in x)]
                kept.append(block)
            conf[key] = kept
    pipes = (cfg.get("service") or {}).get("pipelines") or {}
    pipes.pop("metrics/self-refused", None)
    metrics = (((cfg.get("service") or {}).get("telemetry") or {}).get("metrics") or {})
    metrics.pop("views", None)
    if metrics.get("level") == "detailed":
        metrics.pop("level")
    return cfg


def undo_signal_attribute(relay):
    """0.1.65 (otel-collector-daemonset; the same statements in the deployment, gateway and tailsampling charts): the collector's loss counters carry the attribute `signal`: the three
    `set(attributes["signal"], ...)` statements in the data point statements of transform/self-audit and transform/self-loss. Undone as exactly
    those statements; nothing else is touched."""
    cfg = copy.deepcopy(relay)
    for name in ("transform/self-audit", "transform/self-loss"):
        conf = (cfg.get("processors") or {}).get(name)
        if not isinstance(conf, dict):
            continue
        for block in conf.get("metric_statements") or []:
            if isinstance(block, dict) and isinstance(block.get("statements"), list):
                block["statements"] = [x for x in block["statements"] if not (isinstance(x, str) and x.startswith('set(attributes["signal"], '))]
    return cfg


def undo_wait_for_pods(relay):
    """0.1.66 (otel-collector-daemonset): the audit collector's k8sattributes waits for the list of pods (wait_for_metadata and its time limit). Applied
    to BOTH sides, so a base that has the change loses the same two keys. Only the k8sattributes processor WITHOUT a node filter is touched (the audit
    copies' is the one that has none; the node agent's has its filter), so a wait added to the node agent stays a difference."""
    cfg = copy.deepcopy(relay)
    ka = (cfg.get("processors") or {}).get("k8sattributes")
    if isinstance(ka, dict) and "filter" not in ka:
        ka.pop("wait_for_metadata", None)
        ka.pop("wait_for_metadata_timeout", None)
    return cfg


# otel-collector-daemonset 0.1.67, -deployment 0.3.38, -tailsampling 0.1.31: the pod gains the optional CA volume and its mount (ConfigMap
# krateo-internal-ca, optional) and, in the deployment chart, SSL_CERT_FILE. The declared change, undone on a workload object; nothing else is touched.
def undo_clickhouse_ca_pod(doc):
    spec = ((doc.get("spec") or {}).get("template") or {}).get("spec")
    if not spec:
        return doc
    vols = [v for v in (spec.get("volumes") or []) if v.get("name") != "clickhouse-ca"]
    if vols:
        spec["volumes"] = vols
    else:
        spec.pop("volumes", None)
    for c in (spec.get("containers") or []):
        mounts = [m for m in (c.get("volumeMounts") or []) if m.get("name") != "clickhouse-ca"]
        if mounts:
            c["volumeMounts"] = mounts
        else:
            c.pop("volumeMounts", None)
        env = [e for e in (c.get("env") or []) if not (e.get("name") == "SSL_CERT_FILE" and str(e.get("value", "")).startswith("/etc/clickhouse-ca/"))]
        if env:
            c["env"] = env
        else:
            c.pop("env", None)
    return doc


# otel-collector-daemonset 0.1.73: the audit collector's memory limits. The declared change, undone as exactly these three values; any other value stays
# and shows as a difference.
def undo_audit_memory(doc):
    if not doc["metadata"]["name"].endswith("-audit"):
        return doc
    if doc["kind"] == "ConfigMap":
        limiter = ((doc["data"].get("relay") or {}).get("processors") or {}).get("memory_limiter") or {}
        if limiter.get("check_interval") == "100ms":
            limiter["check_interval"] = "1s"
    if doc["kind"] == "Deployment":
        for c in doc["spec"]["template"]["spec"]["containers"]:
            c["env"] = [e for e in c.get("env") or [] if e != {"name": "GOMEMLIMIT", "value": "800MiB"}]
            limits = (c.get("resources") or {}).get("limits") or {}
            if limits.get("memory") == "1Gi":
                limits["memory"] = "512Mi"
    return doc


# otel-collector-deployment 0.3.38: transform/definitions keeps status.scaleToZero and narrows it to waitingSince. The declared change, undone as
# exactly those two statements; nothing else is touched.
def undo_definition_waiting_since(relay):
    cfg = copy.deepcopy(relay)
    conf = (cfg.get("processors") or {}).get("transform/definitions")
    if not isinstance(conf, dict):
        return cfg
    new = 'keep_keys(body["status"], ["observedGeneration", "conditions", "scaleToZero"])'
    old = 'keep_keys(body["status"], ["observedGeneration", "conditions"])'
    guard = 'keep_keys(body["status"]["scaleToZero"], ["waitingSince"]) where body["status"]["scaleToZero"] != nil'
    for block in conf.get("log_statements") or []:
        if isinstance(block, dict) and isinstance(block.get("statements"), list):
            block["statements"] = [old if x == new else x for x in block["statements"] if x != guard]
    return cfg


def undo_forwarded_chain(relay):
    """0.1.68 (otel-collector-daemonset): the block of the shared `transform` that masks source_xff in the gateway's console line. Applied to BOTH
    sides, so a base that has the change loses the same block. Only a log_statements block whose statements all name source_xff is removed; any
    other block, or a statement of this kind among others, stays a difference."""
    cfg = copy.deepcopy(relay)
    tr = (cfg.get("processors") or {}).get("transform")
    if isinstance(tr, dict) and isinstance(tr.get("log_statements"), list):
        # a block whose statements an earlier undo (the URL masking writes <REDACTED> too) already took out is left with its condition only
        tr["log_statements"] = [b for b in tr["log_statements"]
                                if not ((b.get("statements") and all("source_xff" in x for x in b["statements"]))
                                        or (not b.get("statements") and any("source_xff" in c for c in b.get("conditions") or [])))]
    return cfg


def undo_gateway_bounds(relay):
    """0.1.68 (otel-collector-daemonset): the two bounds on the gateway's access-log row, undone on a render. The blocks of the shared `transform` that
    cut the texts of the gateway's row and its console line and replace mcp.session.id (the blocks whose statements all name one of those keys), and the processor
    transform/gateway-excluded-labels with its place in the pipeline logs/gateway-audit-excluded. Applied to BOTH sides, so a base that has the change
    loses the same parts. Anything else stays a difference."""
    cfg = copy.deepcopy(relay)
    keys = ("a2a.", "{32})", "16384", "FFFD", "agw.ai.original_model", "error", "detail withheld", "a2a.method", "mcp.method.name", "gen_ai.tool.name", "gen_ai.prompt.name", "gen_ai.request.model", "mcp.resource.uri", "mcp.session.id", 'attributes["tool"]')
    tr = (cfg.get("processors") or {}).get("transform")
    if isinstance(tr, dict) and isinstance(tr.get("log_statements"), list):
        tr["log_statements"] = [b for b in tr["log_statements"]
                                if not (b.get("statements") and all(any(k in x for k in keys) and ("TRUNCATED" in x or "SHA256" in x or "mcp.resource.uri" in x or "detail withheld" in x or 'set(attributes["a2a.task.state"], "other")' in x) for x in b["statements"]))]
    (cfg.get("processors") or {}).pop("transform/gateway-excluded-labels", None)
    for p in ((cfg.get("service") or {}).get("pipelines") or {}).values():
        if isinstance(p.get("processors"), list):
            p["processors"] = [x for x in p["processors"] if x != "transform/gateway-excluded-labels"]
    return cfg


MORE_SIGN_IN = "|session_state|session_code|id_token_hint"  # the names added to the list of parameters masked in addresses
LIVE_LIST_SPAN = 'name == "krateo.live.list.dropped"'


PROXY_CONTAINER = 'resource.attributes["k8s.container.name"] == "agentgateway"'
PROXY_ERROR = ('replace_pattern(attributes["error"], "([\\\\s,]body=)', 'replace_pattern(attributes["error"], "((?i:fail(?:ed)? to ', 'replace_pattern(attributes["error"], "((?i:invalid ')


def undo_sign_in_parameters_and_live_list(relay):
    """The collectors after 0.1.70 (daemonset): three more names in the list of parameters masked in addresses, the statements that mask `state`
    beside a sign-in parameter, the SLO filter's condition on the portal's report of a dropped live list, and the two groups and the three
    statements for the gateway proxy's warnings (tests/gateway-proxy-warning-docker.py). Applied to BOTH sides, so a base
    that has the change loses the same parts. The two groups of 0.1.72 for every line of the proxy's container go with them, by the same condition.
    What is masked is proved by tests/otlp-log-routing-docker.py and tests/gateway-proxy-warning-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for name in ("transform", "transform/definitions"):
        for key in ("log_statements", "trace_statements"):
            for block in (procs.get(name) or {}).get(key) or []:
                if isinstance(block, dict) and isinstance(block.get("statements"), list):
                    block["statements"] = [x.replace(MORE_SIGN_IN, "") for x in block["statements"] if "((?i:state))=" not in x]
    tr = procs.get("transform") or {}
    if tr.get("log_statements"):
        tr["log_statements"] = [b for b in tr["log_statements"] if not (isinstance(b, dict) and any(PROXY_CONTAINER in c for c in b.get("conditions") or []))]
        for block in tr["log_statements"]:
            if isinstance(block, dict) and isinstance(block.get("statements"), list):
                block["statements"] = [x for x in block["statements"] if not x.startswith(PROXY_ERROR)]
    spans = ((procs.get("filter/slo-spans") or {}).get("traces") or {}).get("span")
    if spans:
        procs["filter/slo-spans"]["traces"]["span"] = [x for x in spans if x != LIVE_LIST_SPAN]
    return cfg


GATEWAY_ERROR_RULES = tuple(
    'set(attributes["krateo.audit.outcome"], "failure") where attributes["krateo.audit.outcome"] == "success" and ' + x
    for x in ('attributes["error"] != nil and attributes["error"] != ""', 'attributes["mcp.error.code"] != nil',
              r'cache["finish"] != nil and IsMatch(cache["finish"], "^\\s*\\[\\s*\\x22error\\x22(?:\\s*,\\s*\\x22error\\x22)*\\s*\\]\\s*$")')) + (
    'set(cache["finish"], attributes["gen_ai.response.finish_reasons"]) where IsString(attributes["gen_ai.response.finish_reasons"])',
    'set(cache["finish"], String(attributes["gen_ai.response.finish_reasons"])) where IsList(attributes["gen_ai.response.finish_reasons"])')


def undo_gateway_error_fields(relay):
    """0.1.72 (otel-collector-daemonset): the statements that let the outcome of a gateway record read the gateway's error fields. Applied to BOTH
    sides, so a base that has them loses them too. What they do is proved by tests/gateway-audit-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    for block in ((cfg.get("processors") or {}).get("transform/gateway-audit") or {}).get("log_statements") or []:
        if isinstance(block, dict) and isinstance(block.get("statements"), list):
            block["statements"] = [x for x in block["statements"] if x not in GATEWAY_ERROR_RULES]
    return cfg


PLATFORM_KEYS = "([^.]*|[^/]*/.*)"  # the pod labels the node agent stores: keys with a slash, and keys without a dot
WORKLOAD_ANNOTATIONS = {"tag_name": "$$1", "from": "pod",
                        "key_regex": r"resource\.opentelemetry\.io/(service\.(?:name|version|namespace|instance\.id)|deployment\.environment(?:\.name)?)"}
SOURCE_RULE = 'delete_key(attributes, "telemetry.source")'


def undo_resource_names(relay):
    """0.1.72 (otel-collector-daemonset): the resource names of the platform are set by the collector. The two rules of k8sattributes put back to the
    preset's, and the statement on telemetry.source taken out of the pushed-identity transforms. Applied to BOTH sides, so a base that has the change
    loses the same parts. What the rules do is proved by tests/resource-names-kind.py, not here."""
    cfg = copy.deepcopy(relay)
    for name, conf in (cfg.get("processors") or {}).items():
        if not isinstance(conf, dict):
            continue
        if name.split("/")[0] == "k8sattributes" and isinstance(conf.get("extract"), dict):
            ex = conf["extract"]
            for rule in (ex.get("labels") or []) + (ex.get("annotations") or []):
                if rule.get("key_regex") == PLATFORM_KEYS:
                    rule["key_regex"] = "(.*)"
            if WORKLOAD_ANNOTATIONS in (ex.get("annotations") or []):
                ex["annotations"].remove(WORKLOAD_ANNOTATIONS)
                ex["otel_annotations"] = True
                if not ex["annotations"]:
                    del ex["annotations"]
        if name in ("transform/identity-claim", "transform/identity-strip"):
            for signal in ("log", "metric", "trace"):
                for block in conf.get(signal + "_statements") or []:
                    block["statements"] = [x for x in block["statements"] if x != SOURCE_RULE]
    return cfg


def undo_script_output(relay):
    """0.1.72 (otel-collector-daemonset) and 0.3.40 (otel-collector-deployment): the groups that write "text not stored" (the output of check scripts, the
    arguments of a tool call, the output quoted in ChecksUnknown). Applied to BOTH sides, so a base that has them loses them too. What they do is proved by
    tests/script-output-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    tr = (cfg.get("processors") or {}).get("transform") or {}
    if tr.get("log_statements"):
        tr["log_statements"] = [b for b in tr["log_statements"] if not (isinstance(b, dict) and any("text not stored" in x or "krateo.not_stored" in x for x in b.get("statements") or []))]
    return cfg


GATEWAY_BOTH_NAMES = '(instrumentation_scope.name == "request" or instrumentation_scope.name == "agentgateway.access")'
GATEWAY_RENAME = 'set(instrumentation_scope.name, "request") where instrumentation_scope.name == "agentgateway.access" and attributes["gateway"] != nil'
GATEWAY_OWN_KEYS = r'delete_matching_keys(attributes, "^(server\\.address|http\\.request\\.method|http\\.request\\.method_original|http\\.response\\.status_code)$")'
GATEWAY_REWRITTEN = {  # the statement of 0.1.73, whole: the one it replaces
    'append(cache["ips"], cache["peer"]) where cache["peer"] != nil and cache["peer"] != ""': 'append(cache["ips"], cache["peer"]) where cache["peer"] != nil',
    'set(cache["gaps"], Concat([cache["gaps"], ",source_ips"], "")) where cache["peer"] == nil or cache["peer"] == "" or (attributes["source_xff_omitted"] != nil and String(attributes["source_xff_omitted"]) == "true")':
        'set(cache["gaps"], Concat([cache["gaps"], ",source_ips"], "")) where attributes["source_xff_omitted"] != nil and String(attributes["source_xff_omitted"]) == "true"'}
GATEWAY_SCOPE_GROUP = {"context": "scope", "statements": ['set(name, "github.com/krateo-platformops/observability/gateway-audit")', 'set(version, "")']}
GATEWAY_SCOPE_BEFORE = [x.replace("set(", "set(instrumentation_scope.") for x in GATEWAY_SCOPE_GROUP["statements"]]


def undo_gateway_scope_name(relay):
    """0.1.73 (otel-collector-daemonset): the statements that sort the gateway's rows take both names of the scope and leave the name as it is; the audit record's
    scope is written in a group of its own, its keys are the record's own, and a row without a peer is marked; on span events the exception text goes before the content keys.
    Each of them is put back to the statement of before, and only where the whole statement (or the whole group) is the one written here: any other form stays a difference.
    Applied to BOTH sides; a base without them is unchanged. What they do is proved by tests/gateway-audit-docker.py, tests/gateway-refused-hop-docker.py and
    tests/agent-failure-text-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for b in (procs.get("transform/gateway-audit-classify") or {}).get("log_statements") or []:
        s = b["statements"]
        at = [i for i, x in enumerate(s) if x.count(GATEWAY_BOTH_NAMES) == 1]
        if len(at) == 3 and GATEWAY_RENAME not in s:
            s[:] = [x.replace(GATEWAY_BOTH_NAMES, 'instrumentation_scope.name == "request"') for x in s]
            s.insert(at[0], GATEWAY_RENAME)
    audit = procs.get("transform/gateway-audit") or {}
    groups = audit.get("log_statements") or []
    if len(groups) == 2 and groups[1] == GATEWAY_SCOPE_GROUP and groups[0]["statements"][-1].startswith("keep_keys(attributes, "):
        groups[0]["statements"][-1:-1] = GATEWAY_SCOPE_BEFORE
        del groups[1]
    for b in groups[:1]:
        s = b["statements"]
        if s[0] == GATEWAY_OWN_KEYS:
            del s[0]
        s[:] = [GATEWAY_REWRITTEN.get(x, x) for x in s]
    for name in ("transform", "transform/definitions"):
        for b in (procs.get(name) or {}).get("trace_statements") or []:
            s = b["statements"]
            at = [i for i, x in enumerate(s) if x.startswith(FAILURE_TEXT_KEYS)] if b.get("context") == "spanevent" else []
            if len(at) == 3 and at[2] == at[0] + 2 and all(x.startswith('delete_matching_keys(attributes, "^') for x in s[at[2] + 1:at[2] + 4]):  # the order alone; the texts stay
                s[at[0]:at[0] + 6] = s[at[0] + 3:at[0] + 6] + s[at[0]:at[0] + 3]
    return cfg


def undo_method_limit(relay):
    """0.1.73 (otel-collector-daemonset): the statements that cut the HTTP method of the gateway's row at 32 characters, those on its a2a fields (which replace
    the two on a2a.method), the two names added to the counter's list, and the block for the gateway's spans. Applied to BOTH sides. What they do
    is proved by tests/gateway-row-bounds-docker.py and tests/gateway-span-bounds-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    tr = (cfg.get("processors") or {}).get("transform") or {}
    if tr.get("trace_statements"):
        tr["trace_statements"] = [b for b in tr["trace_statements"] if b.get("conditions") != ['instrumentation_scope.name == "agentgateway"']]
    for b in ((cfg.get("processors") or {}).get("transform/gateway-excluded-labels") or {}).get("log_statements") or []:
        b["statements"] = [x.replace("|tasks/list|", "|").replace("|unknown)$", ")$") if x.startswith('set(attributes["a2a.method"]') else x for x in b["statements"]]
    for b in ((cfg.get("processors") or {}).get("transform") or {}).get("log_statements") or []:
        if isinstance(b, dict) and b.get("statements"):
            b["statements"] = [x for x in b["statements"] if not ("TRUNCATED" in x and ("{32})" in x or 'attributes["a2a.' in x)) and not x.startswith('set(attributes["a2a.task.state"]')]
    return cfg


PUSHED_LOG_PROCESSORS = ("transform/pushed-time", "transform/pushed-scope")


def undo_pushed_logs(relay):
    """0.1.73 (otel-collector-daemonset): the two processors that set the time and the scope of pushed log rows, with their places in the pipelines. Applied to
    BOTH sides. What they do is proved by tests/pushed-logs-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    for name in PUSHED_LOG_PROCESSORS:
        (cfg.get("processors") or {}).pop(name, None)
    for p in ((cfg.get("service") or {}).get("pipelines") or {}).values():
        if isinstance(p.get("processors"), list):
            p["processors"] = [x for x in p["processors"] if x not in PUSHED_LOG_PROCESSORS]
    return cfg


def undo_console_entries(relay):
    """0.1.73 (otel-collector-daemonset): the file reader's step that joins the lines of a text in the gateway proxy's log, and the condition that keeps those
    lines out of the general step. Applied to BOTH sides. What they do is proved by tests/console-entries-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    flog = (cfg.get("receivers") or {}).get("filelog") or {}
    if flog.get("operators"):
        flog["operators"] = [o for o in flog["operators"] if o.get("id") != "recombine-gateway"]
        for o in flog["operators"]:
            if o.get("id") == "recombine-multiline" and '"agentgateway"' in o.get("if", ""):
                del o["if"]
    return cfg


INTAKE_COUNT_PIPELINES = ("metrics/platform-names", "metrics/platform-names-counted", "logs/gateway-senders", "metrics/gateway-senders")
INTAKE_COUNT_PROCESSORS = ("transform/platform-names", "filter/platform-names", "transform/platform-names-sender", "transform/platform-names-counted", "transform/gateway-senders")
INTAKE_COUNT_CONNECTORS = ("count/platform-names", "count/gateway-senders")


def undo_intake_counts(relay):
    """0.1.73 (otel-collector-daemonset): the step that deletes the platform's names from pushed metrics (setting `remove`), the count of these names and the count of
    who sends the gateway's access log. Applied to BOTH sides. What they do is proved by tests/platform-names-docker.py and tests/intake-counts-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    pipes = (cfg.get("service") or {}).get("pipelines") or {}
    for name in INTAKE_COUNT_PIPELINES:
        pipes.pop(name, None)
    for name in INTAKE_COUNT_PROCESSORS:
        (cfg.get("processors") or {}).pop(name, None)
    for name in INTAKE_COUNT_CONNECTORS:
        (cfg.get("connectors") or {}).pop(name, None)
    for p in pipes.values():
        if isinstance(p.get("processors"), list):
            p["processors"] = [x for x in p["processors"] if x not in INTAKE_COUNT_PROCESSORS]
    return cfg


def undo_end_reason(relay):
    """0.3.41 (otel-collector-deployment): the reason a container last ended on the points of k8s_cluster. Applied to BOTH sides, so a base that has it
    loses the same key. What it does is proved by tests/container-end-reason-kind.py, not here."""
    cfg = copy.deepcopy(relay)
    kcl = (cfg.get("receivers") or {}).get("k8s_cluster")
    if isinstance(kcl, dict) and kcl.get("resource_attributes") == {"k8s.container.status.last_terminated_reason": {"enabled": True}}:
        kcl.pop("resource_attributes")
    return cfg


IMAGE_TAG_PROCESSORS = ("transform/image-tag-claim", "transform/image-tag")
FILE_SCOPE = "github.com/open-telemetry/opentelemetry-collector-contrib/receiver/filelogreceiver"


LABEL_COPY = ('set(attributes["krateo.io/composition-id"], resource.attributes["k8s.pod.labels.krateo.io/composition-id"]) '
              'where resource.attributes["k8s.pod.labels.krateo.io/composition-id"] != nil')


def undo_event_name(relay):
    """0.1.73 (otel-collector-daemonset): the conditions of transform/event-name are one entry, joined with `and`. Applied to BOTH sides, so a base with two entries reads the
    same. What it does is proved by tests/event-name-docker.py, not here."""
    cfg = copy.deepcopy(relay)
    for g in ((cfg.get("processors") or {}).get("transform/event-name") or {}).get("log_statements") or []:
        if set(g.get("conditions") or []) == {'event_name != ""', 'attributes["event.name"] == nil'}:
            g["conditions"] = ['event_name != "" and attributes["event.name"] == nil']
    return cfg


def undo_stored_names(relay):
    """0.1.70 (otel-collector-daemonset): the rules that keep the stored names, undone on a render. The two image-tag processors with their places in
    the pipelines, container.image.tags in a k8sattributes that also extracts container.image.tag, the block of the shared `transform` that empties
    the file receiver's own scope, the conditions of the tenant shipper's three name statements, and the copy of a label name nothing writes
    (k8s.pod.labels.krateo.io/composition-id), which 0.1.70 removes. Applied to BOTH sides, so a base that has the change loses the same parts. Anything else stays a difference."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for name in IMAGE_TAG_PROCESSORS:
        procs.pop(name, None)
    for p in ((cfg.get("service") or {}).get("pipelines") or {}).values():
        if isinstance(p.get("processors"), list):
            p["processors"] = [x for x in p["processors"] if x not in IMAGE_TAG_PROCESSORS]
    for name, conf in procs.items():
        md = ((conf or {}).get("extract") or {}).get("metadata") if isinstance(conf, dict) else None
        if name.split("/")[0] == "k8sattributes" and md and "container.image.tag" in md:
            conf["extract"]["metadata"] = [x for x in md if x != "container.image.tags"]
    block = {"context": "scope", "conditions": [f'name == "{FILE_SCOPE}"'], "statements": ['set(version, "")', 'set(name, "")']}
    tr = procs.get("transform")
    if isinstance(tr, dict) and isinstance(tr.get("log_statements"), list):
        tr["log_statements"] = [b for b in tr["log_statements"] if b != block]
    guarded = {f'set({t}, {s}) where {s} != nil': f"set({t}, {s})" for t, s in (
        ('attributes["host.pod.name"]', 'attributes["k8s.pod.name"]'), ('attributes["k8s.pod.name"]', 'attributes["vcluster.pod.name"]'),
        ('attributes["k8s.namespace.name"]', 'attributes["vcluster.namespace"]'))}
    for name, conf in procs.items():
        if name.split("/")[0] == "transform" and isinstance(conf, dict):
            for b in conf.get("log_statements") or []:
                if isinstance(b, dict) and b.get("statements"):
                    b["statements"] = [guarded.get(x, x) for x in b["statements"] if x != LABEL_COPY]
    return cfg


SESSION_ACTION = "|idp\\\\.account\\\\.impersonated"
SESSION_KEYS = "|identity_provider\\\\.(impersonator\\\\.(id|name|realm)|groups_at_reading|group_id)"


def undo_impersonated_session(relay):
    """0.1.76 (otel-collector-daemonset): one more name in the expression of audit.exactAddress.actions, and the identity provider's five keys in the statement that
    deletes audit keys from other log records. Applied to BOTH sides, so a base that has the change loses the same texts. Each text is taken out whole and once; any
    other difference in the two statements still shows, also a key or an action of an earlier release that is no longer there."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for proc, start, text in (("transform/address-minimise-audit", 'set(cache["exact"], true) where IsMatch(String(attributes["krateo.action"])', SESSION_ACTION),
                              ("transform", RIGHTS_DELETE, SESSION_KEYS)):
        for g in (procs.get(proc) or {}).get("log_statements") or []:
            if g.get("statements"):
                g["statements"] = [x.replace(text, "", 1) if x.startswith(start) else x for x in g["statements"]]
    return cfg


CLAIMED = "krateo.request.claimed_addresses"
CLAIMED_DELETE = r'delete_matching_keys(attributes, "^krateo\\.request\\.claimed_addresses$")'  # the statement's own text


def undo_claimed_addresses(relay):
    """0.1.77 (otel-collector-daemonset): the field of its own for the addresses named by a request's headers. Taken out: the statement that deletes it from other log
    records, its part of the condition of transform/address-minimise-audit, and its statements there, only when they are those of krateo.request.source_ips
    under other names plus the one for a value that is no list. Applied to BOTH sides, so a base that has the change loses the same. Anything else stays a difference."""
    cfg = copy.deepcopy(relay)
    procs = cfg.get("processors") or {}
    for g in (procs.get("transform") or {}).get("log_statements") or []:
        if g.get("statements") and len(g["statements"]) > 1:
            g["statements"] = [x for x in g["statements"] if x != CLAIMED_DELETE]
    for g in (procs.get("transform/address-minimise-audit") or {}).get("log_statements") or []:
        mine = [x for x in g["statements"] if CLAIMED in x or re.search(r'cache\["(?:c[0-7l][to]|clast|nclaimed)"\]', x)]
        first = [x for x in g["statements"] if x not in mine and ("krateo.request.source_ips" in x or re.search(r'cache\["(?:s[0-7l][to]|slast|nips)"\]', x))]
        want = [re.sub(r'cache\["s([0-7l][to]|last)"\]', r'cache["c\1"]', x.replace("krateo.request.source_ips", CLAIMED)).replace('cache["nips"]', 'cache["nclaimed"]') for x in first]
        if mine and mine[1:] == want and "not IsList(" in mine[0]:
            g["statements"] = [x for x in g["statements"] if x not in mine]
            g["conditions"] = [x.replace(f' or attributes["{CLAIMED}"] != nil', "", 1) for x in g["conditions"]]
    return cfg
