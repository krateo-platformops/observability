#!/usr/bin/env python3
"""otel-collector-export's two allow lists (`scope.include` and `fields`), run as rendered, with a person's name planted in
EVERY place OTLP has for text, so that what leaves is read from the receiving end and not guessed from the config.

Rig (docker only, one network per scenario; nothing is pulled but the chart's own collector image):
  sender      a collector (the chart's image) with an OTLP/HTTP receiver the test POSTs OTLP/JSON to, and OTLP/gRPC exporters to the
              export collector's ports 4317 (logs, metrics, traces) and 4319 (audit): the test controls every field of what is sent
  export      the export collector, started from the Deployment and ConfigMap `helm template` renders, one destination
  standin     the receiver outside: a collector that writes what it receives to a file (the stand-in the other tests use)

Every planted string is "Mario-Rossi:<place>" (a person's name and where it was put). Values the rules allow are "ALLOWED:<place>".
The places: resource attribute and schema URL; scope name, version, attribute, schema URL; log body, attribute, severity text,
event name; span name, attribute, trace state, status message, event name and attribute, link trace state and attribute;
metric name, description, unit, metadata and, in each of the five data point types, the data point attribute; exemplar attribute.

  0. CONTROL, no rule: EVERY planted place arrives. This is what makes the other scenarios mean something: a place that did
     not arrive here could not be shown absent there.
  1. every kind listed with a minimal allow list: outside, only the allowed values, only the allowed attribute keys, and
     only the allowed metric names; the one place no processor can reach (schema URL) is asserted to arrive and is named
  2. every flag true and the planted keys allowed: the places allowed arrive, and the always-removed ones (scope attributes,
     exemplars, an event attribute not in the list) still do not
  3. scope.include on its own and with fields: only the resource that matches every entry leaves; the attributes the
     decision used are gone after it (the decision sees the complete data, then the fields are removed)
  4. a kind that is not listed is untouched while another is listed

Run: python3 tests/export-fields-docker.py [repo-root]     (needs docker, helm and PyYAML)
Exit 0 = every check passed.
"""
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/otel-collector-export"
NS = "krateo-system"
NAME = "Mario-Rossi"
TID = "0123456789abcdef0123456789abcdef"
SID = "0123456789abcdef"
results = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    results.append(ok)
    return ok


def run(*args, check_rc=True):
    return subprocess.run(list(args), check=check_rc, capture_output=True, text=True)


def docker(*args, **kw):
    return run("docker", *args, **kw)


def P(place):
    return f"{NAME}:{place}"


def A(place):
    return f"ALLOWED:{place}"


def kv(k, v):
    return {"key": k, "value": {"stringValue": v}}


def now():
    return str(time.time_ns())


# ------------------------------------------------------------------------------------------------ what is sent
def resource(service="ALLOWED:res.service.name", extra=()):
    return {"attributes": [kv("k8s.namespace.name", "otel-export-test"), kv("service.name", service), kv("plant.res", P("res.attr")), *extra]}


def scope(kind):
    return {"name": P("scope.name"), "version": P("scope.version"), "attributes": [kv("plant.scope", P("scope.attr"))]}


def logs_req(res=None, audit=False):
    rec = {"timeUnixNano": now(), "observedTimeUnixNano": now(), "severityNumber": 9, "severityText": P("log.severityText"),
           "body": {"stringValue": P("log.body")}, "traceId": TID, "spanId": SID, "eventName": P("log.eventName"),
           "attributes": [kv("event.name", A("log.attr")), kv("plant.log", P("log.attr"))]}
    return {"resourceLogs": [{"resource": res or resource(), "schemaUrl": P("res.schemaUrl"),
                              "scopeLogs": [{"scope": scope("logs"), "schemaUrl": P("scope.schemaUrl"), "logRecords": [rec]}]}]}


def traces_req(res=None, links=True):
    """Span A has events and no links; span B has links (and, to find it, an allowed attribute of its own)."""
    base = {"traceId": TID, "spanId": SID, "name": P("span.name"), "kind": 2, "traceState": f"plant={P('span.trace_state')}",
            "startTimeUnixNano": now(), "endTimeUnixNano": now(), "status": {"message": P("status.message"), "code": 2}}
    sa = {**base, "attributes": [kv("http.method", A("span.attr")), kv("plant.span", P("span.attr"))],
          "events": [{"timeUnixNano": now(), "name": P("event.name"), "attributes": [kv("http.method", A("event.attr")), kv("plant.ev", P("event.attr"))]}]}
    sb = {**base, "spanId": "fedcba9876543210", "attributes": [kv("http.method", A("span.attr.links"))],
          "links": [{"traceId": TID, "spanId": SID, "traceState": f"plant={P('link.trace_state')}", "attributes": [kv("plant.link", P("link.attr"))]}]}
    return {"resourceSpans": [{"resource": res or resource(), "schemaUrl": P("res.schemaUrl"),
                               "scopeSpans": [{"scope": scope("traces"), "schemaUrl": P("scope.schemaUrl"), "spans": [sa] + ([sb] if links else [])}]}]}


def metrics_req(res=None):
    def dp(kind, **extra):
        d = {"timeUnixNano": now(), "attributes": [kv("status", A(f"dp.attr.{kind}")), kv("plant.dp", P(f"dp.attr.{kind}"))]}
        d.update(extra)
        return d
    ex = [{"timeUnixNano": now(), "asDouble": 1.0, "traceId": TID, "spanId": SID, "filteredAttributes": [kv("plant.ex", P("exemplar.attr"))]}]

    def metric(name, **body):
        return {"name": name, "description": P("metric.description"), "unit": P("metric.unit"), "metadata": [kv("plant.meta", P("metric.metadata"))], **body}
    ms = [
        metric("krateo.gauge", gauge={"dataPoints": [dp("gauge", asDouble=1.0)]}),
        metric("krateo.sum", sum={"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": [dp("sum", asInt="3")]}),
        metric("krateo.hist", histogram={"aggregationTemporality": 2, "dataPoints": [dp("hist", count="2", sum=3.0, bucketCounts=["1", "1"], explicitBounds=[1.0])]}),
        metric("krateo.exphist", exponentialHistogram={"aggregationTemporality": 2, "dataPoints": [dp("exphist", count="2", sum=3.0, scale=0, zeroCount="0",
                                                                                                     positive={"offset": 0, "bucketCounts": ["1", "1"]})]}),
        metric("krateo.exemplar", gauge={"dataPoints": [dp("exemplar", asDouble=1.0, exemplars=ex)]}),   # a data point that carries an exemplar
        metric("krateo.summary", summary={"dataPoints": [dp("summary", count="2", sum=3.0, quantileValues=[{"quantile": 0.5, "value": 1.0}])]}),
        metric(P("metric.name"), gauge={"dataPoints": [dp("othername", asDouble=1.0)]}),   # a metric whose NAME is not allowed
    ]
    return {"resourceMetrics": [{"resource": res or resource(), "schemaUrl": P("res.schemaUrl"),
                                 "scopeMetrics": [{"scope": scope("metrics"), "schemaUrl": P("scope.schemaUrl"), "metrics": ms}]}]}


PLACES_ALL = sorted({"res.attr", "res.schemaUrl", "scope.name", "scope.version", "scope.attr", "scope.schemaUrl", "log.body", "log.attr", "log.severityText",
                     "log.eventName", "span.name", "span.attr", "span.trace_state", "status.message", "event.name", "event.attr", "link.trace_state", "link.attr",
                     "metric.name", "metric.description", "metric.unit", "metric.metadata", "exemplar.attr"}
                    | {f"dp.attr.{k}" for k in ("gauge", "sum", "hist", "exphist", "summary", "othername", "exemplar")})
# what no processor can reach: OTTL has no path for a schema URL (checked at 0.158), so it leaves as sent. Named, not hidden.
UNREACHABLE = {"res.schemaUrl", "scope.schemaUrl"}


# ------------------------------------------------------------------------------------------------ the rig
def helm_render(root, values):
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(values, f)
    try:
        r = run("helm", "template", "export-test", str(root / CHART), "-n", NS, "-f", f.name)
    finally:
        pathlib.Path(f.name).unlink()
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    return next(d for d in docs if d["kind"] == "ConfigMap"), next(d for d in docs if d["kind"] == "Deployment")


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


class Rig:
    def __init__(self, root, values, tag):
        self.tag, self.net = tag, f"fld-{tag}-{int(time.time())}"
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="fld-"))
        self.tmp.chmod(0o755)
        docker("network", "create", self.net)
        cm, dep = helm_render(root, values)
        c, pod = dep["spec"]["template"]["spec"]["containers"][0], dep["spec"]["template"]["spec"]
        self.image = c["image"]
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.out.chmod(0o777)
        (self.tmp / "relay.yaml").write_text(cm["data"]["relay"])
        (self.tmp / "standin.yaml").write_text(yaml.safe_dump({
            "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
            "exporters": {"file": {"path": "/out/received.json", "flush_interval": "1s"}},
            "service": {"pipelines": {s: {"receivers": ["otlp"], "exporters": ["file"]} for s in ("logs", "metrics", "traces")}}}))
        (self.tmp / "sender.yaml").write_text(yaml.safe_dump({
            "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}, "otlp/audit": {"protocols": {"http": {"endpoint": "0.0.0.0:4328"}}}},
            "exporters": {"otlp": {"endpoint": "krateo-otel-export:4317", "tls": {"insecure": True}, "retry_on_failure": {"enabled": False}},
                          "otlp/audit": {"endpoint": "krateo-otel-export:4319", "tls": {"insecure": True}, "retry_on_failure": {"enabled": False}}},
            "service": {"pipelines": {"logs": {"receivers": ["otlp"], "exporters": ["otlp"]}, "metrics": {"receivers": ["otlp"], "exporters": ["otlp"]},
                                      "traces": {"receivers": ["otlp"], "exporters": ["otlp"]},
                                      "logs/audit": {"receivers": ["otlp/audit"], "exporters": ["otlp/audit"]}}}}))
        for f in self.tmp.iterdir():
            if f.is_file():
                f.chmod(0o644)
        self.start("standin", ["-v", f"{self.tmp / 'standin.yaml'}:/c.yaml:ro", "-v", f"{self.out}:/out"], ["--config=/c.yaml"], alias="standin")
        env = ["-e", "MY_POD_IP=0.0.0.0", "-e", f"OTEL_K8S_NAMESPACE={NS}", "-e", "OTEL_K8S_POD_NAME=export-test"]
        self.start("export", ["--read-only", "--cap-drop", "ALL", *env, "-v", f"{self.tmp / 'relay.yaml'}:/conf/relay.yaml:ro"], c["args"], alias="krateo-otel-export")
        self.sport, self.aport = free_port(), free_port()
        self.start("sender", ["-p", f"127.0.0.1:{self.sport}:4318", "-p", f"127.0.0.1:{self.aport}:4328", "-v", f"{self.tmp / 'sender.yaml'}:/c.yaml:ro"], ["--config=/c.yaml"], alias="sender")
        # Wait for an ANSWER on each published port (a 404 is one), not for the first reply of one of them: docker accepts the connection and
        # resets it until the receiver inside listens, and the sender starts its audit receiver after the other, so the first POST to the
        # audit port could be reset while the plain port already answered. A port that never answers fails the run here.
        for port in (self.sport, self.aport):
            for _ in range(120):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
                    break
                except urllib.error.HTTPError:
                    break
                except Exception:
                    time.sleep(0.5)
            else:
                raise SystemExit(f"FAIL the sender's receiver on port {port} never answered")

    def start(self, name, extra, args, alias):
        a = ["run", "-d", "--name", f"{self.net}-{name}", "--network", self.net, "--network-alias", alias, "--user", "10001:10001", *extra, self.image, *args]
        docker(*a)
        time.sleep(2)
        if docker("inspect", "-f", "{{.State.Running}}", f"{self.net}-{name}").stdout.strip() != "true":
            print(docker("logs", f"{self.net}-{name}", check_rc=False).stderr[-2500:])
            raise SystemExit(f"FAIL {name} did not start")

    def post(self, port, path, body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read()

    def send(self, logs=None, traces=None, metrics=None, audit=None):
        for body, path, port in ((logs, "/v1/logs", self.sport), (traces, "/v1/traces", self.sport), (metrics, "/v1/metrics", self.sport), (audit, "/v1/logs", self.aport)):
            if body is not None:
                self.post(port, path, body)

    def received(self, settle=14):
        """Everything the stand-in has written, after the batch timeout (5 s) and the file flush."""
        time.sleep(settle)
        f = self.out / "received.json"
        text = f.read_text().rpartition("\n")[0] if f.exists() else ""  # whole lines only: the collector may be writing the last one
        return text, [json.loads(l) for l in text.splitlines() if l.strip()]

    def stop(self):
        for n in ("sender", "export", "standin"):
            docker("rm", "-f", f"{self.net}-{n}", check_rc=False)
        docker("network", "rm", self.net, check_rc=False)


def found(text):
    """The planted places present anywhere in what arrived."""
    return {p for p in PLACES_ALL if P(p) in text}


def attr_keys(docs):
    keys = set()

    def walk(o):
        if isinstance(o, dict):
            if "key" in o and "value" in o:
                keys.add(o["key"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(docs)
    return keys


def metric_names(docs):
    names = set()
    for d in docs:
        for rm in d.get("resourceMetrics", []):
            for sm in rm.get("scopeMetrics", []):
                names |= {m["name"] for m in sm.get("metrics", [])}
    return names


def services(docs, root_key):
    out = set()
    for d in docs:
        for r in d.get(root_key, []):
            for a in r["resource"].get("attributes", []):
                if a["key"] == "service.name":
                    out.add(a["value"]["stringValue"])
    return out


DEST = {"name": "out", "endpoint": "http://standin:4318", "protocol": "http", "signals": ["logs", "metrics", "traces", "audit"]}
BASE = {"destinations": [DEST], "scope": {"namespaces": ["otel-export-test"]}}
MIN = {"logs": {"resourceAttributes": ["k8s.namespace.name", "service.name"], "attributes": ["event.name"]},
       "audit": {"resourceAttributes": ["k8s.namespace.name"], "attributes": ["event.name"]},
       "traces": {"resourceAttributes": ["k8s.namespace.name", "service.name"], "attributes": ["http.method"]},
       "metrics": {"resourceAttributes": ["k8s.namespace.name", "service.name"], "attributes": ["status"], "names": ["krateo\\..*"]}}
ALLOWED_KEYS = {"k8s.namespace.name", "service.name", "event.name", "http.method", "status"}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    docker("version", "--format", "{{.Server.Version}}")

    print("== 0. CONTROL: no rule, every planted place arrives")
    rig = Rig(root, BASE, "ctl")
    try:
        rig.send(logs=logs_req(), traces=traces_req(), metrics=metrics_req(), audit=logs_req())
        text, docs = rig.received()
        got = found(text)
        check(got == set(PLACES_ALL), f"all {len(PLACES_ALL)} planted places arrive without a rule" + ("" if got == set(PLACES_ALL) else f" (MISSING: {sorted(set(PLACES_ALL) - got)})"))
        check({"plant.res", "plant.scope", "plant.log", "plant.span", "plant.dp", "plant.ex", "plant.meta", "plant.ev", "plant.link"} <= attr_keys(docs),
              "the planted attribute keys arrive too")
    finally:
        rig.stop()

    print("== 1. every kind listed, a minimal allow list")
    rig = Rig(root, {**BASE, "fields": MIN}, "min")
    try:
        rig.send(logs=logs_req(), traces=traces_req(), metrics=metrics_req(), audit=logs_req())
        text, docs = rig.received()
        got = found(text)
        check(got == UNREACHABLE, f"outside, the only planted places are the ones no processor reaches {sorted(UNREACHABLE)}" + ("" if got == UNREACHABLE else f" (LEAKED: {sorted(got - UNREACHABLE)}; MISSING: {sorted(UNREACHABLE - got)})"))
        check(NAME not in text.replace(P("res.schemaUrl"), "").replace(P("scope.schemaUrl"), ""), "the person's name appears nowhere else in what arrived (not in a key, a name or a value)")
        keys = attr_keys(docs)
        check(keys <= ALLOWED_KEYS and {"event.name", "http.method", "status", "service.name", "k8s.namespace.name"} <= keys, f"only the allowed attribute keys arrive: {sorted(keys)}")
        check(metric_names(docs) == {"krateo.gauge", "krateo.sum", "krateo.hist", "krateo.exphist", "krateo.summary"},
              f"only the allowed metric names arrive, and not the metric whose data point carries an exemplar: {sorted(metric_names(docs))}")
        for v in (A("log.attr"), A("span.attr"), A("dp.attr.gauge"), A("dp.attr.sum"), A("dp.attr.hist"), A("dp.attr.exphist"), A("dp.attr.summary")):
            check(v in text, f"the allowed value {v} arrives")
        check('"exemplars"' not in text and '"links"' not in text and A("span.attr.links") not in text, "no exemplar and no link arrives: the span with links and the data point with an exemplar do not leave")
        check(A("span.attr") in text and '"events"' in text and P("event.name") not in text and A("event.attr") not in text, "the span without links leaves; its event is emptied (still there, no name, no attribute)")
        check(text.count(A("log.attr")) == 2, "audit (its own allow list) and logs both deliver their allowed attribute: exactly one record each")
    finally:
        rig.stop()

    print("== 2. every flag true, the planted keys allowed")
    allow = {"logs": {"resourceAttributes": ["k8s.namespace.name", "service.name", "plant.res"], "attributes": ["event.name", "plant.log"], "body": True, "scope": True, "metadata": True},
             "traces": {"resourceAttributes": ["k8s.namespace.name", "service.name", "plant.res"], "attributes": ["http.method", "plant.span"], "spanName": True, "events": True,
                        "links": True, "statusMessage": True, "scope": True, "metadata": True},
             "metrics": {"resourceAttributes": ["k8s.namespace.name", "service.name", "plant.res"], "attributes": ["status", "plant.dp"], "names": ["krateo\\..*"], "scope": True, "metadata": True,
                         "exemplars": True}}
    rig = Rig(root, {**BASE, "fields": allow}, "all")
    try:
        rig.send(logs=logs_req(), traces=traces_req(), metrics=metrics_req())
        text, docs = rig.received()
        got = found(text)
        want = set(PLACES_ALL) - {"scope.attr", "event.attr", "metric.name", "dp.attr.othername"}
        check(got == want, "what is allowed arrives, and only that" + ("" if got == want else f" (LEAKED: {sorted(got - want)}; MISSING: {sorted(want - got)})"))
        check(A("event.attr") in text and P("event.attr") not in text, "an allowed event keeps the attributes in the list and loses the others")
        check(P("link.attr") in text and P("exemplar.attr") in text, "links: true and exemplars: true leave a link and an exemplar as sent, their attributes too (documented)")
        check("plant.scope" not in attr_keys(docs), "scope attributes never arrive")
    finally:
        rig.stop()

    print("== 3. scope.include, alone and with fields")
    rs = [("r1-match", [kv("team", "a1"), kv("needed", "yes")]), ("r2-other-value", [kv("team", "zzz"), kv("needed", "yes")]),
          ("r3-no-team", [kv("needed", "yes")]), ("r4-no-needed", [kv("team", "a1")])]

    def many(builder, root_key):
        reqs = [builder(resource(service=s, extra=e)) for s, e in rs]
        return {root_key: [x for r in reqs for x in r[root_key]]}
    inc = {"include": [{"attribute": "team", "matches": "a.*"}, {"attribute": "needed"}]}
    for label, vals, expect_attrs in (("include alone", {**BASE, "scope": {**BASE["scope"], **inc}}, {"k8s.namespace.name", "service.name", "plant.res", "team", "needed"}),
                                      ("include with fields (the decision reads team and needed, the fields then remove them)",
                                       {**BASE, "scope": {**BASE["scope"], **inc}, "fields": {k: v for k, v in MIN.items() if k != "audit"}}, {"k8s.namespace.name", "service.name"})):
        rig = Rig(root, vals, "inc")
        try:
            rig.send(logs=many(logs_req, "resourceLogs"), traces=many(lambda r: traces_req(r, links=False), "resourceSpans"), metrics=many(metrics_req, "resourceMetrics"))
            text, docs = rig.received()
            for key, sig in (("resourceLogs", "logs"), ("resourceSpans", "traces"), ("resourceMetrics", "metrics")):
                sv = services(docs, key)
                check(sv == {"r1-match"}, f"{label}: {sig}: only the resource that matches every entry leaves ({sorted(sv)})")
            res_keys = {a["key"] for d in docs for k in ("resourceLogs", "resourceSpans", "resourceMetrics") for r in d.get(k, []) for a in r["resource"].get("attributes", [])}
            check(res_keys == expect_attrs, f"{label}: the resource attributes outside are {sorted(res_keys)}")
        finally:
            rig.stop()
    sigs = {"include": [{"attribute": "team", "matches": "a.*", "signals": ["metrics"]}]}
    rig = Rig(root, {**BASE, "scope": {**BASE["scope"], **sigs}}, "inc-sig")
    try:
        rig.send(logs=many(logs_req, "resourceLogs"), traces=many(lambda r: traces_req(r, links=False), "resourceSpans"), metrics=many(metrics_req, "resourceMetrics"))
        text, docs = rig.received()
        everyone = {s for s, _ in rs}
        check(services(docs, "resourceLogs") == everyone and services(docs, "resourceSpans") == everyone,
              "include with signals [metrics]: logs and traces are not narrowed (all four resources leave)")
        check(services(docs, "resourceMetrics") == {"r1-match", "r4-no-needed"},
              f"include with signals [metrics]: metrics are narrowed to the resources that have a matching team ({sorted(services(docs, 'resourceMetrics'))})")
    finally:
        rig.stop()
    rig = Rig(root, BASE, "inc-ctl")
    try:
        rig.send(logs=many(logs_req, "resourceLogs"))
        text, docs = rig.received(settle=10)
        check(services(docs, "resourceLogs") == {s for s, _ in rs}, "CONTROL: without include all four resources leave")
    finally:
        rig.stop()

    print("== 4. a kind that is not listed is untouched")
    rig = Rig(root, {**BASE, "fields": {"traces": MIN["traces"]}}, "one")
    try:
        rig.send(logs=logs_req(), traces=traces_req())
        text, docs = rig.received(settle=10)
        logs_text = json.dumps([d for d in docs if "resourceLogs" in d])
        traces_text = json.dumps([d for d in docs if "resourceSpans" in d])
        check(P("log.body") in logs_text and P("log.attr") in logs_text and P("scope.name") in logs_text, "logs, not listed, arrive whole")
        check(P("span.name") not in traces_text and P("span.attr") not in traces_text and A("span.attr") in traces_text, "traces, listed, arrive with the allowed fields only")
    finally:
        rig.stop()

    bad = results.count(False)
    print(f"{bad} failure(s) of {len(results)} checks")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
