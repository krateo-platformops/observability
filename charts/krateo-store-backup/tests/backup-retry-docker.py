#!/usr/bin/env python3
"""krateo-store-backup: what the chart does with a failed store call (the loop by time), and the totals above 2^31.

A shim in front of the AWS CLI fails chosen calls, in the plan stage (a read) and the finalize stage (the put of metadata.json). The shim REPLACES the
CLI, so there are no attempts inside it; the loop by time around the call is the chart's own (the CLI's pattern against a real store is in
store-refusal-docker.py and, for the same function, charts/krateo-audit-worm/tests/s3-retry-docker.py):
  1. a call that fails with an error that may pass is repeated until the time (here 6 s, pause 1 s) is spent, then the run ends with the same reason words
     as before (store_unreachable for a read, metadata_failed for the put), the failure logged once with its error, store_retries a true count of the
     repeats, and nothing in the store a later run could use; a call that fails twice and then passes makes a run that succeeds with store_retries 2
  2. a refusal (AccessDenied) and a key that is not there are final answers: reason store_credentials, store_retries 0, one call only
  3. the words for a refusal and for a missing key are matched in the CLI's own error form only: a connection error on a key
     holding 0403 is store_unreachable; each command's real refusals (s3api, s3 cp, s3 rm, put) are 'refused'
  4. totals above 2^31: the sum of the row counts, as the chart's script computes it in the ClickHouse image (mawk), and the run line
  5. the Job's time limit: a TERM while a stage waits for the store writes the run line with reason deadline at once
Run: python3 charts/krateo-store-backup/tests/backup-retry-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import re
import sys
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"])
SET = {"name": "audit", "databases": ["appdb"], "schedule": "0 * * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 30}
P = "pre/audit/"


def injected():
    """How many calls the shim matched in the last run (0 = the test did not inject anything)."""
    f = L.last_work / "inject.calls"
    return len(f.read_text().split()) if f.exists() else 0


def shim(cmdline_test, times, message, code=255):
    """An aws wrapper that fails the first <times> calls whose arguments satisfy a shell test, with message on stderr and exit code."""
    d = L.tmp / "shim"
    d.mkdir(exist_ok=True)
    d.chmod(0o755)
    # The chart's own AWS() puts the CLI's options (--endpoint-url, --cli-read-timeout, --cli-connect-timeout) BEFORE the command: skip them all to
    # reach `s3api list-objects-v2` and the like, then hand them on unchanged. (A test on $1 alone never matched, and every injected fault was a no-op.)
    (d / "aws").write_text(f'''#!/bin/sh
ep=""; opts=""
while :; do
  case "$1" in
    --endpoint-url) ep=$2; shift 2 ;;
    --cli-read-timeout|--cli-connect-timeout) opts="$opts $1 $2"; shift 2 ;;
    *) break ;;
  esac
done
if {cmdline_test}; then
  echo x >> /work/inject.calls
  n=$(cat /work/fails.count 2>/dev/null || echo 0)
  if [ "$n" -lt {times} ]; then echo $((n+1)) > /work/fails.count; echo "{message}" >&2; exit {code}; fi
fi

exec /usr/local/bin/aws --endpoint-url "$ep" $opts "$@"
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

    # 1. a failed call that may pass is repeated by time, then ends the run
    fast = {"STORE_RETRY_SECONDS": "6", "STORE_RETRY_PAUSE": "1"}
    before = sorted(L.keys(P))
    rc, outs, ln = L.run(docs, "audit", shims=shim(LIST, 99, CONNECT), env_extra=fast, allow_retries=True)
    ok(injected() > 0, "CONTROL the injected fault was called ({} calls matched): without it every case below would pass or fail for nothing".format(injected()))
    err = "\n".join(o[2] for o in outs)
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "store_unreachable" and 3 <= ln["store_retries"] <= 7, "a read that keeps failing: store_unreachable after about 6 s, store_retries a true count of the repeats", (rc, ln))
    ok(err.count("store: the call failed") == 1 and "Could not connect" in err and "attempt 2 failed" in err, "the final failure is logged once, with its error, and each repeat has its own line", err[-700:])
    ok(sorted(L.keys(P)) == before, "and nothing was written")
    rc, outs, ln = L.run(docs, "audit", shims=shim(LIST, 2, CONNECT), env_extra=fast, allow_retries=True)
    ok(injected() > 0, "CONTROL the injected fault was called ({} calls matched): without it every case below would pass or fail for nothing".format(injected()))
    ok(ln and ln["result"] == "success" and ln["store_retries"] == 2, "a read that fails twice and then passes: the run succeeds, store_retries 2", (rc, ln))
    rc, outs, ln = L.run(docs, "audit", shims=shim(PUT, 99, CONNECT), env_extra=fast, allow_retries=True)
    ok(injected() > 0, "CONTROL the injected fault was called ({} calls matched): without it every case below would pass or fail for nothing".format(injected()))
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "metadata_failed" and ln["store_retries"] >= 3, "the put of metadata.json that keeps failing: reason metadata_failed, repeats counted", (rc, ln))
    err = "\n".join(o[2] for o in outs)
    ok("writing metadata.json to the store failed" in err and "Could not connect" in err, "and the detail names the step and carries the client's error, not a stale file", err[-500:])
    # 2. a refusal, and a missing key, are final
    rc, outs, ln = L.run(docs, "audit", shims=shim(LIST, 99, "An error occurred (AccessDenied) when calling the ListObjectsV2 operation: Access Denied", 254))
    ok(injected() > 0, "CONTROL the injected fault was called ({} calls matched): without it every case below would pass or fail for nothing".format(injected()))
    ok(rc != 0 and ln and ln["reason"] == "store_credentials" and ln["store_retries"] == 0, "AccessDenied: reason store_credentials, store_retries 0 (one call, no repeat)", (rc, ln))

    # 3. the words that mean "refused" or "not there" are matched only in the CLI's own error form, never in the text around it (a key or an id
    #    may hold 403 or 404 anywhere: a backup id of 4 March, 20261222T040312Z, holds 0403)
    key403 = f"{P}20261222T040312Z-4041403a/20261222T040312Z-4041403a/metadata.json"
    conn = f"Could not connect to the endpoint URL: \"http://s3.example:9000/backups/{key403}\""
    rc, outs, ln = L.run(docs, "audit", shims=shim(LIST, 99, conn), env_extra=fast, allow_retries=True)
    ok(injected() > 0, "CONTROL the injected fault was called ({} calls matched): without it every case below would pass or fail for nothing".format(injected()))
    ok(rc != 0 and ln and ln["reason"] == "store_unreachable", "a connection error on a key holding 0403 and 404 is store_unreachable, not store_credentials", (rc, ln))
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

    # 4. totals above 2^31, with the chart's own line, in the server image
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
    # 5. the Job's time limit: TERM while the plan stage waits for a store that does not answer. The kubelet kills 30 s after the TERM; the line must be
    #    written long before that, with reason deadline, and the stage must end with 143.
    hang = L.tmp / "hang"
    hang.mkdir(exist_ok=True)
    hang.chmod(0o755)
    (hang / "aws").write_text('#!/bin/sh\nsleep 600\n')
    (hang / "aws").chmod(0o755)
    stamp = {}

    def watch(stage, name, proc):
        if stage != "plan":
            return
        import threading
        import time as _t

        def kill():
            _t.sleep(4)
            stamp["term"] = _t.time()
            lab.sh("docker", "kill", "--signal=TERM", name, check=False)
        threading.Thread(target=kill, daemon=True).start()
    import time
    t0 = time.time()
    rc, outs, ln = L.run(docs, "audit", shims=hang, watch=watch, allow_retries=True)
    plan = outs[0]
    took = time.time() - stamp.get("term", time.time())
    lines = [json.loads(x) for x in plan[2].splitlines() if x.startswith('{"event":"krateo.backup.run"')]
    ok(stamp.get("term") is not None, "CONTROL the TERM was sent to the plan stage")
    ok(plan[1] == 143 and lines and lines[-1]["result"] == "failed" and lines[-1]["reason"] == "deadline", "the plan stage ended with 143 and wrote the run line: failed, reason deadline", (plan[1], plan[2][-400:]))
    ok("deadline: stopped by TERM in the plan stage" in plan[2], "and the log names the stage", plan[2][-300:])
    ok(time.time() - t0 < 60 and took < 30, f"all of it within the kubelet's 30 s of grace ({time.time() - t0:.0f} s in all)")
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
