#!/usr/bin/env python3
"""krateo-store-backup: the store retry (visible, bounded, never on a refusal) and the totals above 2^31.

A shim in front of the AWS CLI fails chosen calls, in the plan stage (a read) and the finalize stage (the put of metadata.json):
  1. one failed attempt: the run succeeds, the failed attempt is logged with its error, store_retries is 1, the metadata.json exists
  2. every attempt fails: three attempts (store_retries 2), the same reason words as without a retry (store_unreachable for a read,
     metadata_failed for the put), and nothing in the store a later run could use
  3. a refusal (AccessDenied) and a key that is not there are final answers: no retry, store_retries 0, reason store_credentials
  4. in every other suite a run that needed a retry fails the suite (lab.run raises): a control here with a store that fails once
  5. the words for a refusal and for a missing key are matched in the CLI's own error form only: a connection error on a key
     holding 0403 is retried and is store_unreachable; each command's real refusals (s3api, s3 cp, s3 rm, put) are 'refused'
  6. totals above 2^31: the sum of the row counts, as the chart's script computes it in the ClickHouse image (mawk), and the run line
Run: python3 charts/krateo-store-backup/tests/backup-retry-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"])
SET = {"name": "audit", "databases": ["appdb"], "schedule": "0 * * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 30}
P = "pre/audit/"


def shim(cmdline_test, times, message, code=255):
    """An aws wrapper that fails the first <times> calls whose arguments satisfy a shell test, with message on stderr and exit code."""
    d = L.tmp / "shim"
    d.mkdir(exist_ok=True)
    d.chmod(0o755)
    (d / "aws").write_text(f'''#!/bin/sh
if [ "$1" = "--endpoint-url" ]; then ep=$2; shift 2; fi
if {cmdline_test}; then
  n=$(cat /work/fails.count 2>/dev/null || echo 0)
  if [ "$n" -lt {times} ]; then echo $((n+1)) > /work/fails.count; echo "{message}" >&2; exit {code}; fi
fi
exec /usr/local/bin/aws --endpoint-url "$ep" "$@"
''')
    (d / "aws").chmod(0o755)
    return d


LIST = '[ "$1" = s3api ] && [ "$2" = list-objects-v2 ]'
PUT = '[ "$1" = s3api ] && [ "$2" = put-object ]'
CONNECT = "Could not connect to the endpoint URL: simulated"

try:
    L.start()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now() - number, number FROM numbers(300)")
    docs = L.render(L.sets_values([SET]))

    # 1. one failure of a read, one of the put
    for what, test in (("a read of the plan stage", LIST), ("the put of metadata.json", PUT)):
        rc, outs, ln = L.run(docs, "audit", shims=shim(test, 1, CONNECT), allow_retries=True)
        err = "\n".join(o[2] for o in outs)
        ok(rc == 0 and ln and ln["result"] == "success" and ln["store_retries"] == 1, f"{what} fails once: the run succeeds and the run line says store_retries 1", (rc, ln))
        ok("store: attempt 1 of 3 failed" in err and "Could not connect" in err, "the failed attempt is logged with its error", err[-500:])
        ok(f"{P}{ln['backup_id']}/{ln['backup_id']}/metadata.json" in L.keys(P) or any(k.endswith("/metadata.json") for k in L.keys(P)), "and the backup has its metadata.json", L.keys(P)[-3:])
    # 2. every attempt fails
    before = sorted(L.keys(P))
    rc, outs, ln = L.run(docs, "audit", shims=shim(LIST, 99, CONNECT), allow_retries=True)
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "store_unreachable" and ln["store_retries"] == 2, "every read fails: three attempts, reason store_unreachable as without a retry", (rc, ln))
    ok(sorted(L.keys(P)) == before, "and nothing was written")
    rc, outs, ln = L.run(docs, "audit", shims=shim(PUT, 99, CONNECT), allow_retries=True)
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "metadata_failed" and ln["store_retries"] == 2, "every put of metadata.json fails: three attempts, reason metadata_failed", (rc, ln))
    err = "\n".join(o[2] for o in outs)
    ok("writing metadata.json to the store failed" in err and "Could not connect" in err, "and the detail names the step and carries the client's error, not a stale file", err[-500:])
    # 3. a refusal, and a missing key, are final
    rc, outs, ln = L.run(docs, "audit", shims=shim(LIST, 99, "An error occurred (AccessDenied) when calling the ListObjectsV2 operation: Access Denied", 254), allow_retries=True)
    ok(rc != 0 and ln and ln["reason"] == "store_credentials" and ln["store_retries"] == 0, "AccessDenied is not retried: store_retries 0, reason store_credentials", (rc, ln))
    # 4. control: the lab fails a run that needed a retry
    try:
        L.run(docs, "audit", shims=shim(LIST, 1, CONNECT))
        ok(False, "CONTROL a run that needed a retry fails the suite")
    except RuntimeError as e:
        ok("store retries" in str(e), "CONTROL a run that needed a retry makes lab.run raise (every other suite fails on one)", str(e))

    # 6. the words that mean "refused" or "not there" are matched only in the CLI's own error form, never in the text around it (a key or an id
    #    may hold 403 or 404 anywhere: a backup id of 4 March, 20261222T040312Z, holds 0403)
    key403 = f"{P}20261222T040312Z-4041403a/20261222T040312Z-4041403a/metadata.json"
    conn = f"Could not connect to the endpoint URL: \"http://s3.example:9000/backups/{key403}\""
    rc, outs, ln = L.run(docs, "audit", shims=shim(PUT, 1, conn), allow_retries=True)
    ok(rc == 0 and ln and ln["result"] == "success" and ln["store_retries"] == 1, "a connection error on a key holding 0403 and 404 is retried (store_retries 1), not taken for a refusal", (rc, ln))
    rc, outs, ln = L.run(docs, "audit", shims=shim(LIST, 99, conn), allow_retries=True)
    ok(rc != 0 and ln and ln["reason"] == "store_unreachable" and ln["store_retries"] == 2, "and when it never recovers it is store_unreachable, not store_credentials", (rc, ln))
    lib = next(d for d in docs if d["kind"] == "ConfigMap")["data"]["lib.sh"]
    defs = "\n".join(x.strip() for x in lib.splitlines() if x.strip().startswith(("STORE_REFUSED=", "STORE_ABSENT=")))
    ok("STORE_REFUSED" in defs and "STORE_ABSENT" in defs, "CONTROL both patterns were found in the chart's lib.sh", defs)

    def cli_err(key, secret, *args):
        env = ["-e", f"AWS_ACCESS_KEY_ID={key}", "-e", f"AWS_SECRET_ACCESS_KEY={secret}", "-e", "AWS_DEFAULT_REGION=us-east-1", "-e", "AWS_EC2_METADATA_DISABLED=true",
               "-e", "AWS_REQUEST_CHECKSUM_CALCULATION=when_required", "-e", "AWS_RESPONSE_CHECKSUM_VALIDATION=when_required", "-e", "AWS_MAX_ATTEMPTS=1"]
        r = lab.sh("docker", "run", "--rm", "--network", L.net, *env, "--entrypoint", "aws", lab.S3CLI, "--endpoint-url", L.endpoint, *args, check=False)
        return r.returncode, (r.stdout + r.stderr)

    def verdict(text):
        script = defs + '\nif printf "%s" "$T" | grep -Eq "$STORE_REFUSED"; then echo refused; elif printf "%s" "$T" | grep -Eq "$STORE_ABSENT"; then echo absent; else echo other; fi'
        return lab.sh("docker", "run", "--rm", "-e", f"T={text}", "--entrypoint", "sh", lab.CLIENT, "-c", script).stdout.strip()
    ok(verdict(conn) == "other", "the connection error text with 0403 matches neither pattern", verdict(conn))
    existing = next(k for k in L.keys(P) if k.endswith("metadata.json"))
    nothing_key, nothing_secret, _ = L.make_user("nothing", ["s3:GetBucketLocation"])
    cases = [
        ("s3api list-objects-v2, no ListBucket", ("s3api", "list-objects-v2", "--bucket", L.bucket, "--prefix", P), nothing_key, nothing_secret, "refused"),
        ("s3 cp, no GetObject", ("s3", "cp", f"s3://{L.bucket}/{existing}", "-"), nothing_key, nothing_secret, "refused"),
        ("s3 rm, no DeleteObject", ("s3", "rm", f"s3://{L.bucket}/{existing}"), nothing_key, nothing_secret, "refused"),
        ("s3api put-object, no PutObject", ("s3api", "put-object", "--bucket", L.bucket, "--key", "x/y", "--body", "/etc/hostname"), nothing_key, nothing_secret, "refused"),
        ("an unknown access key", ("s3api", "list-objects-v2", "--bucket", L.bucket), "NOSUCHKEYID1234567", "x" * 30, "refused"),
        ("a wrong secret key", ("s3api", "list-objects-v2", "--bucket", L.bucket), L.root_key, "w" * 30, "refused"),
        ("s3 cp of a key that is not there", ("s3", "cp", f"s3://{L.bucket}/{P}no/such/0403/key", "-"), L.root_key, L.root_secret, "absent"),
        ("s3api get-object of a key that is not there", ("s3api", "get-object", "--bucket", L.bucket, "--key", "no/such/0403", "/dev/null"), L.root_key, L.root_secret, "absent"),
    ]
    for what, args, k, sec, want in cases:
        code, text = cli_err(k, sec, *args)
        print("INFO  " + what + " ->", text.strip().replace("\n", " ")[:200], flush=True)
        ok(code != 0 and verdict(text) == want, f"the CLI's real answer to {what} is '{want}'", (code, text[-200:], verdict(text)))

    # 5. totals above 2^31, with the chart's own line, in the server image
    cm = next(d for d in docs if d["kind"] == "ConfigMap")["data"]["backup.sh"]
    line = next(x.strip() for x in cm.splitlines() if x.strip().startswith("rows=$(awk"))
    print("INFO  the chart's sum:", line, flush=True)
    script = "mkdir -p /w && W=/w\nprintf 'appdb.a\\t2000000000\\nappdb.b\\t1500000000\\nappdb.c\\t7\\n' > $W/rows.after\n" + line + "\necho \"rows=$rows\""
    out = lab.sh("docker", "run", "--rm", "--entrypoint", "sh", lab.CLIENT, "-c", script).stdout.strip()
    ok(out == "rows=3500000007", "the sum of the row counts above 2^31 is printed in full (mawk would print 3.5e+09)", out)
    old = lab.sh("docker", "run", "--rm", "--entrypoint", "sh", lab.CLIENT, "-c",
                 "printf 'a\\t2000000000\\nb\\t1500000000\\n' | awk -F'\\t' '{s+=$2} END {print s+0}'").stdout.strip()
    ok("e+" in old, "CONTROL the old form of the sum does print an exponent in this image", old)
    fin = next(d for d in docs if d["kind"] == "ConfigMap")["data"]["finalize.sh"]
    ok("--argjson rows" in fin and "tonumber" not in line, "the run line takes the number as JSON (no float formatting after the sum)")
    big = lab.sh("docker", "run", "--rm", "--entrypoint", "sh", lab.S3CLI, "-c", "jq -nc --argjson r 3500000007 --argjson b 9000000000000 '{rows:$r, bytes:$b}'").stdout.strip()
    ok(big == '{"rows":3500000007,"bytes":9000000000000}', "jq keeps a large rows and bytes whole", big)
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
