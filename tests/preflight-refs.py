#!/usr/bin/env python3
"""Self-test for hack/preflight-refs.py: the gate must count what it should and refuse what it must.

No network: the scan runs on temporary trees via `--list`.
Run: python3 tests/preflight-refs.py
"""
import importlib.util
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "hack" / "preflight-refs.py"
spec = importlib.util.spec_from_file_location("preflight_refs", SCRIPT)
pf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pf)

VALUES = """image:
  repository: ghcr.io/acme/widget
  tag: "1.2.3"
"""
CHART_REF = """    url: oci://ghcr.io/acme/charts/gadget
    version: 0.4.5
"""
failures = []


def check(name, cond, detail=""):
    print("%-4s %s %s" % ("ok" if cond else "FAIL", name, detail))
    if not cond:
        failures.append(name)


def write(base, rel, text):
    p = pathlib.Path(base) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def cli(tree):
    r = subprocess.run([sys.executable, str(SCRIPT), "--list", str(tree)], capture_output=True, text=True)
    return r.returncode, r.stdout


# 1. A values.yaml image ref under charts/ is counted (the original defect: charts/ was pruned).
with tempfile.TemporaryDirectory() as d:
    write(d, "charts/x/values.yaml", VALUES)
    write(d, "manifest.yaml", CHART_REF)
    charts, images = pf.scan(d)
    check("charts/x/values.yaml image counted", ("ghcr.io", "acme/widget", "1.2.3") in {i[:3] for i in images}, repr(images))
    check("chart ref counted", len(charts) == 1, repr(charts))

# 2. An empty tree fails the floor, in the library and through the command line.
with tempfile.TemporaryDirectory() as d:
    charts, images = pf.scan(d)
    check("empty tree: floor_errors reports both", len(pf.floor_errors(charts, images)) == 2)
    rc, out = cli(d)
    check("empty tree: exit 1", rc == 1 and "examined 0 image refs, expected at least" in out, out.strip().splitlines()[-2:].__repr__())

# 3. A ref under charts/x/charts/ (vendored dependency) is ignored, and the skip is reported.
with tempfile.TemporaryDirectory() as d:
    write(d, "charts/x/charts/dep/values.yaml", VALUES)
    skipped = set()
    charts, images = pf.scan(d, skipped)
    check("vendored ref ignored", not images and not charts, repr(images))
    check("vendored dir listed as skipped", "charts/x/charts/" in skipped, repr(skipped))
    write(d, "charts/x/values.yaml", VALUES)
    _, images = pf.scan(d)
    check("sibling charts/x/values.yaml still counted", len(images) == 1)

# 4. Fixture directories stay skipped.
with tempfile.TemporaryDirectory() as d:
    write(d, "charts/x/tests/values.yaml", VALUES)
    check("tests/ fixture ignored", not pf.scan(d)[1])

# 5. Split keys in values.yaml: counted wherever the tag sits, and what cannot be resolved is listed.
SPLIT = """app:
  image:
    repository: clickhouse/clickhouse-server
    # a long comment block between the keys,
    # as in this repository's charts,
    # pushes the tag out of any short line window,
    # and a digest pin is part of the tag
    # (five lines)
    tag: "26.8-alpine@sha256:abc"
other:
  image:
    registry: ghcr.io
    repository: acme/gadget
    version: 2.0.0
digested:
  repository: quay.io/acme/pinned
  digest: sha256:def
templated:
  image:
    repository: ghcr.io/acme/templated
    tag: "{{ .Chart.AppVersion }}"
untagged:
  image:
    repository: otel/collector
dependency:
  repository: oci://ghcr.io/acme
"""
with tempfile.TemporaryDirectory() as d:
    write(d, "charts/x/values.yaml", SPLIT)
    unchecked = []
    _, images = pf.scan(d, None, unchecked)
    got = {i[:3] for i in images}
    check("split keys with a comment gap and a digest counted",
          ("docker.io", "clickhouse/clickhouse-server", "26.8-alpine@sha256:abc") in got, repr(got))
    check("registry + repository + version counted", ("ghcr.io", "acme/gadget", "2.0.0") in got, repr(got))
    check("repository + digest counted", ("quay.io", "acme/pinned", "sha256:def") in got, repr(got))
    check("exactly the three resolvable mappings counted", len(images) == 3, repr(got))
    reasons = {(u[0], u[1]): u[3] for u in unchecked}
    check("templated tag listed as skipped with file and path",
          "templated tag" in reasons.get(("charts/x/values.yaml", "templated.image"), ""), repr(unchecked))
    check("absent tag listed as skipped with file and path",
          "no tag" in reasons.get(("charts/x/values.yaml", "untagged.image"), ""), repr(unchecked))
    check("oci:// repository is a chart dependency, not listed", len(unchecked) == 2, repr(unchecked))
    rc, out = cli(d)
    check("--list prints each skipped mapping",
          "charts/x/values.yaml:" in out and "templated.image" in out and "untagged.image" in out, out[:300])

# 6. The measured floor holds on this repository itself.
charts, images = pf.scan(str(ROOT))
check("this repo meets the floor", not pf.floor_errors(charts, images), "%d chart refs, %d image refs" % (len(charts), len(images)))
check("this repo: krateo-slo-rollup's split-key image is counted",
      any(i[3] == "charts/krateo-slo-rollup/values.yaml" and i[1] == "clickhouse/clickhouse-server" for i in images))

# 7. A registry that answers 401 with a Bearer challenge hands out an anonymous token: followed once, no credentials, https only.
import io, urllib.error, urllib.request  # noqa: E402


class FakeResp(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(challenge, known_tags, seen):
    def op(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        hdrs = {} if isinstance(req, str) else {k.lower(): v for k, v in req.header_items()}
        seen.append((url, hdrs))
        if url.startswith("https://tok.example/token"):
            return FakeResp(b'{"token": "anon"}')
        if hdrs.get("authorization") == "Bearer anon":
            if url.rsplit("/", 1)[1] in known_tags:
                return FakeResp(b"{}")
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        raise urllib.error.HTTPError(url, 401, "unauthorized", {"WWW-Authenticate": challenge}, None)
    return op


real = urllib.request.urlopen
CH = 'Bearer realm="https://tok.example/token/",service="reg.example",scope="aws"'
try:
    seen = []
    urllib.request.urlopen = fake_urlopen(CH, {"1.0.0"}, seen)
    check("a 401 with a Bearer challenge is followed anonymously and the public tag resolves", pf.registry_get_once("reg.example", "o/img", "1.0.0") == 200)
    check("the token was asked for with the challenge's service and scope, and no credentials were sent",
          any("service=reg.example" in u and "scope=aws" in u for u, _ in seen) and not any("basic" in h.get("authorization", "").lower() for _, h in seen))
    check("a tag the registry does not have still fails (404)", pf.registry_get_once("reg.example", "o/img", "9.9.9") == 404)
    urllib.request.urlopen = fake_urlopen('Bearer realm="http://tok.example/token/",service="reg.example"', {"1.0.0"}, [])
    check("a challenge whose realm is not https is not followed (401 stays)", pf.registry_get_once("reg.example", "o/img", "1.0.0") == 401)
    urllib.request.urlopen = fake_urlopen('Basic realm="x"', {"1.0.0"}, [])
    check("a challenge that is not Bearer is not followed (401 stays)", pf.registry_get_once("reg.example", "o/img", "1.0.0") == 401)
finally:
    urllib.request.urlopen = real

# 8. A registry that does not ANSWER (429, 5xx, timeout) is not a missing reference: retried with a limit,
# Retry-After honoured, then reported as NOT CHECKED. 404 and 401 stay answers, never retried.
import email.message  # noqa: E402


def http_error(code, **headers):
    h = email.message.Message()
    for k, v in headers.items():
        h[k.replace("_", "-")] = v
    return urllib.error.HTTPError("https://r/v2/x", code, "x", h, io.BytesIO(b""))


def run_get(script):
    calls, sleeps = [], []

    def fake(req, timeout=None):
        calls.append(req)
        step = script[min(len(calls) - 1, len(script) - 1)]
        if isinstance(step, BaseException):
            raise step
        return step
    real_open, real_sleep = urllib.request.urlopen, pf.time.sleep
    urllib.request.urlopen, pf.time.sleep = fake, sleeps.append
    try:
        return pf.registry_get("reg.example", "o/img", "1.0.0"), calls, sleeps
    finally:
        urllib.request.urlopen, pf.time.sleep = real_open, real_sleep


code, calls, sleeps = run_get([http_error(429), FakeResp(b"{}")])
check("429 then 200 resolves", code == 200 and len(calls) == 2, repr(code))
code, calls, sleeps = run_get([http_error(429, Retry_After="7"), FakeResp(b"{}")])
check("Retry-After 7 waits 7 seconds", sleeps == [7], repr(sleeps))
code, calls, sleeps = run_get([http_error(429, Retry_After="3600"), FakeResp(b"{}")])
check("Retry-After is capped", sleeps == [pf.MAX_WAIT], repr(sleeps))
code, calls, sleeps = run_get([http_error(429)])
check("always 429: ATTEMPTS tries, then 'did not answer'", pf.unanswered(code) and len(calls) == pf.ATTEMPTS, "%r %d" % (code, len(calls)))
code, calls, sleeps = run_get([http_error(503), OSError("timed out")])
check("5xx and a timeout are the same", pf.unanswered(code) and len(calls) == pf.ATTEMPTS, repr(code))
for want in (404, 401):
    code, calls, sleeps = run_get([http_error(want)])
    check("%d is final on the first try" % want, code == want and len(calls) == 1 and not pf.unanswered(code), repr(code))
code, calls, sleeps = run_get([http_error(401, WWW_Authenticate='Bearer realm="https://tok.example/token",service="r"'), http_error(429)])
check("a token service that answers 429 is not a 401", pf.unanswered(code), repr(code))

out = io.StringIO()
real_stdout = sys.stdout
sys.stdout = out
try:
    bad, no_answer = pf.check_all([("reg.example", "o/chart", "1.0.0", "a.yaml", 3)],
                                  [("reg.example", "o/img", "1.0.0", "b.yaml", 4)],
                                  get=lambda h, p, v: 429 if p == "o/img" else 404)
finally:
    sys.stdout = real_stdout
check("404 is bad, 429 is not checked", len(bad) == 1 and bad[0][0] == "chart" and len(no_answer) == 1 and no_answer[0][0] == "image")
check("the listing marks the unchecked one SKIP", "SKIP " in out.getvalue() and "FAIL" in out.getvalue(), out.getvalue())

sys.exit(1 if failures else 0)
