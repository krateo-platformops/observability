"""The collector tables, made by the chart's own schema Job, for a test that runs a real collector against a throwaway ClickHouse.

The collector charts run their ClickHouse exporters with create_schema false (0.1.64 of otel-collector-daemonset and its siblings): the
tables come from krateo-observability's schema Job. A test that starts a collector must therefore make the tables first, and it does so
here with the Job's own steps, rendered from the chart and run by the Job's own script (apply.sh), never with a second copy of the
definitions. Only the steps of the collector tables are kept (the billing views need users and databases a plain test server lacks).
Needs helm and docker. Used by the tests that start a collector."""
import pathlib
import re
import subprocess

import yaml

from clickhouse_users_expected import apply_schema

# The steps that make what the exporters write: otel_*, krateo_audit and the trace-id lookup table and its view. The dedup window steps stay
# (they are part of what a cluster has), the billing steps and everything else go.
KEEP = re.compile(r"^\d+-(?:table-(?:otel_[a-z_]+|krateo_audit)|view-otel_traces_trace_id_ts_mv|column-otel_logs-[A-Za-z]+|setting-otel_[a-z_]+-dedup-window)(?:\.guard)?\.sql$")


def collector_schema(root, *helm_args):
    """The schema ConfigMap's data (apply.sh and the collector steps), from `helm template` of krateo-observability."""
    root = pathlib.Path(root)
    r = subprocess.run(["helm", "template", "t", str(root / "charts/krateo-observability"), "-n", "krateo-system",
                        "--set", "global.clickhouseDefaultUser.closed=false", *helm_args], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("helm template krateo-observability failed: " + r.stderr[-300:])
    cm = next(d for d in yaml.safe_load_all(r.stdout)
              if d and d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))
    data = {k: v for k, v in cm["data"].items() if k == "apply.sh" or KEEP.match(k)}
    if not any(k.endswith("table-otel_logs.sql") for k in data):
        raise SystemExit("the rendered schema has no otel_logs step: the step names changed, update KEEP in tests/chart_schema.py")
    return data


def make_tables(container, root=".", user="default", password="", *helm_args):
    """Run the Job's script in `container` against its own server, as `user`. Returns (exit code, log). A test that gets a non-zero code
    must fail on it: its collector would otherwise insert into tables that do not exist."""
    return apply_schema(container, collector_schema(root, *helm_args), user, password)


def make_tables_kube(kubectl, root=".", user="default", env_password="CLICKHOUSE_PASSWORD", *helm_args):
    """The same, in a ClickHouse POD of a kind cluster. `kubectl` is the command that runs something in that pod up to and including `--`,
    without -i (for example ["kubectl", "-n", ns, "exec", "deploy/ch", "--"]): only the call that has an input gets -i. The Job's script reads CLICKHOUSE_PASSWORD from the
    environment, so `env_password` names the pod's own variable that holds it (the pod of these tests already has it). Returns (code, log)."""
    import io
    import tarfile
    data = collector_schema(root, *helm_args)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for k, v in data.items():
            b = v.encode()
            ti = tarfile.TarInfo(k)
            ti.size = len(b)
            ti.mode = 0o644
            t.addfile(ti, io.BytesIO(b))
    at = kubectl.index("exec") + 1
    r = subprocess.run([*kubectl[:at], "-i", *kubectl[at:], "sh", "-c", "rm -rf /schema && mkdir /schema && tar -x -C /schema"], input=buf.getvalue(), capture_output=True)
    if r.returncode != 0:
        return r.returncode, "copy failed: " + r.stderr.decode()[-300:]
    script = f'CH_HOST=127.0.0.1 CH_USER={user} CLICKHOUSE_PASSWORD="${env_password}" SCHEMA_BACKOFF=1 SCHEMA_ATTEMPTS=3 sh /schema/apply.sh'
    p = subprocess.run([*(a for a in kubectl if a != "-i"), "sh", "-c", script], capture_output=True, text=True)   # no input: without -i
    return p.returncode, p.stderr
