#!/usr/bin/env python3
"""sre-certificate-expiry-warning: the rendered Alert, and its where run in ClickHouse over cert-manager's and other services' lines.

The rule warns about a certificate that is expiring or untrusted. On a production cluster it went ALERT on one line,
cert-manager renewing its own webhook serving certificate (pkg/server/tls/dynamic_source.go, Info level):

  I1201 13:01:04.001603 1 dynamic_source.go:147] "Certificate needs renewal" logger="cert-manager" reason="certificateAboutToExpire"

That is the renewal working, not a certificate that is not being renewed. The rule excludes that one message
from that one file; everything else still counts.

1. Render. The Alert in the core tier, above 1 over 1h, a plain count of log rows, and a where that carries the
   exclusion and the filelog source predicate.

2. Run. A throwaway ClickHouse of the version a production cluster runs, otel_logs from a production cluster's own DDL
   (tests/fixtures/otel_logs.sql), rows shaped like the filelog receiver's (klog text in Body, the Deployment as
   ServiceName). Each case is one row; the test counts the rows the RENDERED where matches.

   must NOT count   the routine line above, from the webhook and from the controller pod
   must count       a cert-manager failure line from the same file (Error level, the message cert-manager's source
                    writes at that call, with an expiry error as synthetic text), an Error line from the
                    certificates controllers about an expiring certificate (synthetic), another service's JSON
                    expiry warning, an x509 verification failure
   controls         an unrelated cert-manager Info line and the routine line under another telemetry.source do
                    not count; without the exclusion the routine line DOES count (the test sees the bug it fixes);
                    the same message text from another file or from another service still counts (the exclusion is
                    the one message of the one file)
   changedObjects  a composition controller's line that lists the objects it changed must not count, under any title, although an
                   object's name holds both words; with the field error, or with the word only in its text, a line must count
   netd            GKE's netd Pod-object dump (netlink_metrics.go, "pods are:") must not count; a netd line with a
                   real x509 expiry error must; the dump text from another service must (the exclusion is netd's)

Run: python3 tests/certificate-expiry-alert-docker.py [repo-root]
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import json
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
DDL = "tests/fixtures/otel_logs.sql"
CHART = "charts/krateo-observability"
NAME = "sre-certificate-expiry-warning"
NS = "krateo-system"
EXCLUSION = ("NOT (positionCaseInsensitive(Body, 'dynamic_source.go') > 0 "
             "AND positionCaseInsensitive(Body, '\"Certificate needs renewal\"') > 0) AND ")
NETD_EXCLUSION = ("NOT (ServiceName = 'netd' AND positionCaseInsensitive(Body, 'netlink_metrics.go') > 0 "
                  "AND positionCaseInsensitive(Body, 'pods are:') > 0) AND ")
REPAIRED = " OR JSONExtractString(Body, 'msg') = 'composition repaired again'"
CHANGED_EXCLUSION = f"NOT ((JSONHas(Body, 'changedObjects'){REPAIRED}) AND NOT JSONHas(Body, 'error')) AND "
BY_TITLE = "JSONExtractString(Body, 'msg') != 'Composition drift detected and self-healed' AND "  # the rule before 0.1.137
WANT = {"threshold": 1, "thresholdType": "above", "interval": "1h"}
FAILS = 0

ROUTINE = ('I1201 13:01:04.001603       1 dynamic_source.go:147] "Certificate needs renewal" '
           'logger="cert-manager" reason="certificateAboutToExpire"')
# Synthetic klog line shaped like GKE's netd Pod-object dump; the pod spec is made up.
NETD_DUMP = ('I1212 11:00:01.895497       1 netlink_metrics.go:199] pods are: map["10.0.0.10":"&Pod{ObjectMeta:{demo-pod demo '
             'labels:map[app:demo] ... Args:[--tls-certificate-expiry-warning=72h] ...}"]')
NAMED = "observability.krateo.io/v1alpha1/Alert/krateo-system/sre-certificate-expiry-warning"


def changed(msg, objects=(NAMED,), **more):
    """A composition controller's line about what it changed; the fields are the controller's, the values are made up.
    The chart's name holds both words too, so a line without an object would count as well if the rule asked for a content."""
    return json.dumps({"level": "info", "msg": msg, "package": "oci://registry.example.invalid/charts/certificate-expiry-demo", "desiredStateChange": "", "created": 0, "deleted": 0,
                       "patched": 1, "changedObjects": None if objects is None else list(objects), "changedObjectsOmitted": 0,
                       "changedPaths": {o: ["spec.where"] for o in objects or ()}, **more})


TITLES = {  # the five lines of the composition controller that carry changedObjects
    "drift": "Composition drift detected and self-healed",
    "upgrade": "Composition upgraded to a changed desired state",
    "retry": "Composition upgrade retried after a failed revision",
    "update": "Update wrote a helm revision; Observe's reconcile had not fully converged",
    "healed": "Composition's failed release healed against what its failed revision applied",
}


def repaired(msg="composition repaired again", **more):
    return json.dumps({"level": "warn", "msg": msg, "object": NAMED, "paths": ["spec.where"], "repairs": 3, **more})


# (case id, ServiceName, Body, telemetry.source, must count)
CASES = [
    ("routine-webhook", "cert-manager-webhook", ROUTINE, "", False),
    ("routine-controller", "cert-manager", ROUTINE, "", False),
    ("fail-dynamic-source", "cert-manager-webhook",
     'E1201 13:02:10.120000       1 dynamic_source.go:223] "Failed to generate serving certificate, retrying..." '
     'logger="cert-manager" err="certificate expired at 2026-12-01T12:00:00Z and the CA could not sign a new one" interval="1s"', "", True),
    ("fail-certificates-controller", "cert-manager",
     'E1201 13:03:00.500000       1 controller.go:167] "re-queuing item due to error processing" '
     'logger="cert-manager.certificates-issuing" err="renewal failed: certificate krateo-system/web expires in 2d and issuer is not ready"', "", True),
    ("other-service-json", "payments-api",
     json.dumps({"level": "warn", "msg": "TLS certificate expires in 3 days", "service": "payments-api"}), "", True),
    ("other-service-x509", "orders-api",
     json.dumps({"level": "error", "msg": "upstream call failed: x509: certificate signed by unknown authority"}), "", True),
    ("same-message-other-file", "cert-manager-webhook",
     'I1201 13:01:04.001603       1 other_source.go:10] "Certificate needs renewal" logger="cert-manager" reason="certificateAboutToExpire"', "", True),
    ("same-message-other-service", "payments-api",
     json.dumps({"level": "info", "msg": "\"Certificate needs renewal\" reason=certificateAboutToExpire"}), "", True),
    ("netd-pod-dump", "netd", NETD_DUMP, "", False),
    ("netd-own-x509", "netd",
     'E1212 11:05:00.000000       1 tls.go:50] dial failed: x509: certificate has expired or is not yet valid', "", True),
    ("other-service-netd-dump-text", "payments-api", NETD_DUMP, "", True),
    *((f"changed-{line}-{form}", "widgets-v1-controller", changed(title, objects=objects), "", False)
      for line, title in TITLES.items() for form, objects in (("null", None), ("empty", ()), ("named", (NAMED,)))),
    ("changed-any-other-title", "gadgets-v2-controller", changed("A made-up title"), "", False),
    ("healed-nothing", "widgets-v1-controller",
     json.dumps({"level": "info", "msg": "Composition's failed release cannot be healed: its failed revision carries no record of what was applied", "release": "demo",
                 "revision": 3, "recorded": False}), "", False),
    ("repaired-again", "widgets-v1-controller", repaired(), "", False),
    ("repaired-again-with-error", "widgets-v1-controller", repaired(error="x509: certificate signed by unknown authority"), "", True),
    ("repaired-again-quoted", "payments-api", repaired(msg="seen: composition repaired again"), "", True),
    ("changed-with-error", "widgets-v1-controller",
     changed(TITLES["healed"], objects=("v1/ConfigMap/demo/app",), error="calling webhook: x509: certificate has expired or is not yet valid"), "", True),
    ("quotes-changed-objects", "payments-api",
     json.dumps({"level": "warn", "msg": "the certificate of payments expires in 3 days; seen beside \"changedObjects\":[\"demo\"]"}), "", True),
    ("quotes-changed-objects-text", "payments-api", 'W the certificate of payments expires in 3 days; seen beside {"changedObjects":["demo"]}', "", True),
    ("changed-objects-further-down", "payments-api",
     json.dumps({"level": "warn", "msg": "TLS certificate expires in 3 days", "request": {"changedObjects": ["demo"]}}), "", True),
    ("control-unrelated-info", "cert-manager-webhook",
     'I1201 13:01:05.000000       1 dynamic_source.go:292] "Updated cert-manager TLS certificate" logger="cert-manager" DNSNames=["cert-manager-webhook"]', "", False),
    ("control-other-source", "cert-manager-webhook", ROUTINE, "k8s-events", False),
]


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def render(root):
    chart = root / CHART
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", NS],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Alert" and d["metadata"]["name"] == NAME]
    check(len(docs) == 1, f"{NAME} renders once with the default values ({len(docs)}): the core tier")
    if not docs:
        return None
    spec = docs[0]["spec"]
    for k, want in WANT.items():
        check(spec.get(k) == want, f"{NAME}: spec.{k} = {spec.get(k)!r}" + ("" if spec.get(k) == want else f", want {want!r}"))
    check(not any(k in spec for k in ("groupBy", "metricRef", "aggregation", "value", "source", "consecutiveWindows")),
          f"{NAME}: a plain count of log rows")
    where = spec.get("where", "")
    check("ResourceAttributes['telemetry.source'] = ''" in where, f"{NAME}: the where reads the filelog source")
    check(EXCLUSION in where, f"{NAME}: the where excludes cert-manager's dynamic_source.go \"Certificate needs renewal\" line")
    check(where.count(CHANGED_EXCLUSION) == 1 and "self-healed" not in where, f"{NAME}: the where excludes a line by its own field changedObjects, not by its title")
    check(NETD_EXCLUSION in where, f"{NAME}: the where excludes GKE's netd netlink_metrics.go \"pods are:\" dump")
    return spec


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql, data=None):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=data.encode() if data is not None else None, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


def load_cases(port):
    ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
    rows = []
    for i, (cid, service, body, source, _) in enumerate(CASES):
        rows.append({"Timestamp": (ts + dt.timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": service,
                     "Body": body, "SeverityText": "",
                     "ResourceAttributes": {"k8s.namespace.name": "cert-manager" if "cert-manager" in service else NS,
                                            "k8s.deployment.name": service, "service.name": service,
                                            "telemetry.source": source},
                     "LogAttributes": {"case": cid}})
    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))


def counts(port, where):
    out = ch(port, f"SELECT LogAttributes['case'], count() FROM otel_logs WHERE ({where}) GROUP BY 1 FORMAT TSV")
    return {k: int(n) for k, n in (l.split("\t") for l in out.split("\n") if l)}


def replay(root, spec):
    ddl = re.sub(r"\nTTL [^\n]*", "", (root / DDL).read_text())
    where = spec["where"]
    port = free_port()
    name = f"cert-expiry-alert-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123",
                    "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE], check=True, capture_output=True)
    try:
        for _ in range(90):
            try:
                if ch(port, "SELECT 1").strip() == "1":
                    break
            except Exception:
                time.sleep(1)
        else:
            check(False, "ClickHouse never answered")
            return
        ch(port, ddl)
        load_cases(port)
        check(counts(port, "1") == {c[0]: 1 for c in CASES}, f"{len(CASES)} synthetic rows loaded, one per case")
        got = counts(port, where)
        for cid, _, _, _, must in CASES:
            n = got.get(cid, 0)
            check((n > 0) == must, f"{cid}: {'counts' if n else 'does not count'} ({n} row), "
                                   f"{'must count' if must else 'must NOT count'}")
        no_netd = counts(port, where.replace(NETD_EXCLUSION, ""))
        check(no_netd.get("netd-pod-dump", 0) == 1, "control: without the netd exclusion the dump line counts (this test sees the false firing)")
        titled = counts(port, where.replace(CHANGED_EXCLUSION, BY_TITLE))
        want = {f"changed-{line}-{form}": int(line != "drift") for line in TITLES for form in ("null", "empty", "named")}
        check({k: titled.get(k, 0) for k in want} == want, "control: by the one old title the other four lines count, in all three forms (this test sees the false firing)")
        filled = counts(port, where.replace("JSONHas(Body, 'changedObjects')", "JSONLength(Body, 'changedObjects') > 0"))
        check(all(filled.get(f"changed-{line}-{form}", 0) == (form != "named") for line in TITLES for form in ("null", "empty", "named")),
              "control: a rule that asks for a content counts the lines with null and with an empty list")
        no_repaired = counts(port, where.replace(REPAIRED, ""))
        check(no_repaired.get("repaired-again", 0) == 1, "control: without its message the line about a repeated repair counts (this test sees the false firing)")
        no_error = counts(port, where.replace(CHANGED_EXCLUSION, "NOT JSONHas(Body, 'changedObjects') AND "))
        check(no_error.get("changed-with-error", 0) == 0, "control: by the field alone the refused certificate is lost (this test sees the miss)")
        loose = counts(port, where.replace(EXCLUSION, ""))
        check(loose.get("routine-webhook", 0) == 1 and loose.get("routine-controller", 0) == 1,
              "control: without the exclusion the routine line counts (this test sees the false firing)")
        check(loose.get("control-unrelated-info", 0) == 0 and loose.get("control-other-source", 0) == 0,
              "control: without the exclusion the unrelated line and the other-source row still do not count")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    spec = render(root)
    if spec:
        replay(root, spec)
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
