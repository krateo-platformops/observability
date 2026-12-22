#!/usr/bin/env python3
"""pathStyle false: ClickHouse and the AWS CLI must address the SAME object.

The chart builds the URL it gives ClickHouse (s3_url in lib.sh) and tells the AWS CLI how to address (addressing_style in
init_aws). This renders the chart with each style, runs the rendered functions in bash, and checks that the URL ClickHouse is given
is the request line the CLI sends: path style <endpoint>/<bucket>/<key>; virtual style <scheme>://<bucket>.<host>[:port]/<key>.
The CLI's own side is the rule of botocore, measured with `aws --debug` against a closed port: virtual style for a bucket that
is a DNS label, path style for any other name (a dot, an upper-case letter, an underscore). The chart refuses those with
pathStyle false (a guard), so the two cannot differ. Needs helm and PyYAML, no docker. Run from the repo root.
"""
import pathlib
import re
import subprocess
import sys
import tempfile

import yaml

CHART = pathlib.Path(__file__).resolve().parent.parent
fails = 0


def check(cond, what, detail=""):
    global fails
    print(("PASS  " if cond else "FAIL  ") + what + ("" if cond else f"  {detail}"), flush=True)
    fails += 0 if cond else 1


def render(endpoint, bucket, path_style):
    v = {"s3": {"endpoint": endpoint, "bucket": bucket, "prefix": "pre", "pathStyle": path_style},
         "credentials": {"existingSecret": {"name": "k"}}, "clickhouse": {"credentialsSecret": {"name": "c"}},
         "networkPolicy": {"enabled": False},
         "sets": [{"name": "one", "databases": ["d"], "schedule": "0 1 * * *", "retentionDays": 30}]}
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        yaml.safe_dump(v, f)
        f.flush()
        r = subprocess.run(["helm", "template", "t", str(CHART), "-f", f.name], capture_output=True, text=True)
    return r


def lib_of(rendered):
    for d in yaml.safe_load_all(rendered):
        if d and d.get("kind") == "ConfigMap":
            return d["data"]["lib.sh"]


def s3_url(lib, endpoint, bucket, path_style, key):
    fn = re.search(r"^s3_url\(\) \{.*?^\}$", lib, re.S | re.M).group(0)
    script = f"S3_ENDPOINT={endpoint} S3_BUCKET={bucket} S3_PATH_STYLE={path_style}\n{fn}\ns3_url '{key}'"
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout


def cli_request(endpoint, bucket, path_style, key):
    """What botocore sends for an object, for a DNS-label bucket (virtual) or any bucket (path)."""
    scheme, host = endpoint.split("://")
    if path_style:
        return f"{endpoint}/{bucket}/{key}"
    return f"{scheme}://{bucket}.{host}/{key}"


for endpoint in ("http://store.example:9000", "https://s3.example.net", "https://s3.eu-west-1.example.net:8443"):
    for ps in (True, False):
        r = render(endpoint, "backups", ps)
        check(r.returncode == 0, f"renders: {endpoint} pathStyle {ps}", r.stderr[-300:])
        lib = lib_of(r.stdout)
        got = s3_url(lib, endpoint, "backups", "true" if ps else "false", "pre/one/c/b")
        want = cli_request(endpoint, "backups", ps, "pre/one/c/b")
        check(got == want, f"ClickHouse's URL is the CLI's request: {got}", f"want {want}")
        want_cfg = "addressing_style = path" if ps else "addressing_style = virtual"
        check(want_cfg in lib, f"the CLI is told {want_cfg}")

for bucket in ("my.dotted.bucket", "My_Bucket", "ab"):
    r = render("https://s3.example.net", bucket, False)
    check(r.returncode != 0 and "must be a DNS label" in r.stderr, f"pathStyle false refuses the bucket {bucket!r}", r.stderr[-200:])
    r = render("https://s3.example.net", bucket, True)
    check(r.returncode == 0, f"pathStyle true accepts the bucket {bucket!r} (both sides use path style)", r.stderr[-200:])

print("\nALL PASSED" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)
