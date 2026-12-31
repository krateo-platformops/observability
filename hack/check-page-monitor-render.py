#!/usr/bin/env python3
"""Render tests of charts/krateo-page-monitor: what must be refused, and what the pod must look like.

The chart has no default for the portal, its pages or the sign-in Secret, so a render without one is refused with a text
that says which; a path that could leave the portal's origin is refused; the pod is one replica that is recreated, two
containers of one pinned image, restricted, with no service account token, the credentials as files of a Secret and in no
environment variable, and requests that add up to 0.4 CPU and 1 GiB; the NetworkPolicy allows DNS, the portal's PORT and,
when set, the OTLP endpoint's port; the Alert and the NetworkPolicy are switches.

Run: python3 hack/check-page-monitor-render.py [repo-root]     Needs helm and PyYAML.
Exit 0 = every check passed.
"""
import json
import pathlib
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CHART = ROOT / "charts" / "krateo-page-monitor"
fails = 0

OK = {
    "portalUrl": "https://portal.example.com",
    "pages": [{"path": "/"}, {"path": "/dashboard?tab=1", "stay": 5}],
    "signIn": {"existingSecret": {"name": "page-monitor-signin"}},
}


def check(what, ok, detail=""):
    global fails
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'} {what}" + (f" -- {detail}" if not ok and detail else ""))


def merge(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def helm(values=None, base=OK, release="pm"):
    vals = merge(base, values or {}) if base is not None else (values or {})
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(vals, f)
    r = subprocess.run(["helm", "template", release, str(CHART), "-f", f.name], capture_output=True, text=True)
    pathlib.Path(f.name).unlink()
    docs = [d for d in yaml.safe_load_all(r.stdout) if d] if r.returncode == 0 else []
    return r.returncode, docs, r.stderr


def kind(docs, k):
    return [d for d in docs if d["kind"] == k]


def refused(what, values, phrase, base=OK):
    # By the template's own text, or (a value the closed schema can already tell is wrong) by the schema's.
    rc, _, err = helm(values, base)
    ok = rc != 0 and (phrase in err or "values don't meet the specifications of the schema" in err)
    check(f"refused: {what}", ok, err.strip()[-300:] if not ok else "")


# ---- what is refused --------------------------------------------------------------------------------------------------

rc, _, err = helm({}, None)
check("refused: no values at all (no portal, no page, no Secret)", rc != 0 and "portalUrl is required" in err, err[-200:])
refused("no portalUrl", {"portalUrl": ""}, "portalUrl is required")
refused("a portalUrl with a path", {"portalUrl": "https://portal.example.com/app"}, "portalUrl")
refused("a portalUrl with a trailing slash", {"portalUrl": "https://portal.example.com/"}, "portalUrl")
refused("a portalUrl that is not http(s)", {"portalUrl": "ftp://portal.example.com"}, "portalUrl")
refused("no pages", {"pages": []}, "pages is required")
refused("a path without a leading slash", {"pages": [{"path": "dashboard"}]}, "must begin with a single")
refused("a path that names another origin (//host)", {"pages": [{"path": "//evil.example/x"}]}, "must begin with a single")
refused("a path with a space", {"pages": [{"path": "/a b"}]}, "must begin with a single")
refused("a page that is not an object", {"pages": ["/"]}, "must be an object")
refused("no sign-in Secret", {"signIn": {"existingSecret": {"name": ""}}}, "signIn.existingSecret.name is required")
refused("an interval below 60", {"intervalSeconds": 30}, "intervalSeconds")
refused("a formOrigin with a path", {"signIn": {"formOrigin": "https://idp.example.com/realm"}}, "formOrigin")
refused("a formOrigin that is not http(s)", {"signIn": {"formOrigin": "idp.example.com"}}, "formOrigin")
refused("a sign-in timeout below 10", {"signIn": {"timeoutSeconds": 3}}, "timeoutSeconds")
refused("a slow retry under 15 minutes", {"signIn": {"retryAfterMinutes": 10}}, "retryAfterMinutes")
refused("a slow retry that is not a whole number", {"signIn": {"retryAfterMinutes": 20.5}}, "retryAfterMinutes")
rc0, docs0, err0 = helm({"signIn": {"retryAfterMinutes": 0}})
check("a slow retry of 0 (stop) and one of 15 are accepted", rc0 == 0 and helm({"signIn": {"retryAfterMinutes": 15}})[0] == 0, err0[-200:])
refused("an empty backoff", {"signIn": {"backoffMinutes": []}}, "backoff")
refused("an OTLP endpoint that is not a URL", {"otlp": {"endpoint": "collector:4318"}}, "otlp.endpoint")
refused("a ready timeout above the limit", {"ready": {"timeoutSeconds": 500}}, "timeoutSeconds")
refused("a value the closed schema does not know", {"nothingLikeThis": 1}, "nothingLikeThis")

# ---- the pod ----------------------------------------------------------------------------------------------------------

rc, docs, err = helm()
check("the example values render", rc == 0, err[-300:])
if rc == 0:
    dep = kind(docs, "Deployment")[0]
    spec = dep["spec"]
    pod = spec["template"]["spec"]
    cs = {c["name"]: c for c in pod["containers"]}
    check("one replica, recreated (the browser stays open: one session)", spec["replicas"] == 1 and spec["strategy"]["type"] == "Recreate")
    check("two containers of ONE image, pinned by tag and digest", set(cs) == {"browser", "monitor"}
          and cs["browser"]["image"] == cs["monitor"]["image"] and "@sha256:" in cs["browser"]["image"]
          and ":" in cs["browser"]["image"].split("@")[0].rsplit("/", 1)[-1], str({c["image"] for c in cs.values()}))
    ann = yaml.safe_load((CHART / "Chart.yaml").read_text())["annotations"]["krateo.io/images"].split()
    check("the image is declared in krateo.io/images (by tag)", cs["browser"]["image"].split("@")[0] in ann, f"{ann}")
    check("no service account token, on the pod and on the account", pod["automountServiceAccountToken"] is False
          and kind(docs, "ServiceAccount")[0]["automountServiceAccountToken"] is False)
    psc = pod["securityContext"]
    check("pod security: non-root, seccomp RuntimeDefault", psc["runAsNonRoot"] is True and psc["seccompProfile"]["type"] == "RuntimeDefault")
    for n, c in cs.items():
        sc = c["securityContext"]
        check(f"{n}: no privilege escalation, no capability", sc["allowPrivilegeEscalation"] is False and sc["capabilities"]["drop"] == ["ALL"]
              and not sc.get("privileged"))
    check("the script container's root filesystem is read only", cs["monitor"]["securityContext"]["readOnlyRootFilesystem"] is True)
    vols = {v["name"]: v for v in pod["volumes"]}
    check("/dev/shm is a memory volume", vols["dshm"]["emptyDir"]["medium"] == "Memory")
    check("the sign-in Secret is a volume of files", vols["signin"]["secret"]["secretName"] == "page-monitor-signin"
          and {i["path"] for i in vols["signin"]["secret"]["items"]} == {"username", "password"})
    check("the browser container runs chromedriver ALONE (no Grid, no Java), its log off, and its probes run inside the container",
          cs["browser"]["command"][0] == "/usr/bin/chromedriver" and "--log-level=OFF" in cs["browser"]["command"]
          and "httpGet" not in cs["browser"]["readinessProbe"] and "httpGet" not in cs["browser"]["livenessProbe"], str(cs["browser"].get("command")))
    check("the credentials are in no environment variable and no argument",
          not cs["monitor"].get("env") and all(("secret" not in json.dumps(e).lower() and "password" not in json.dumps(e).lower())
                                               for e in cs["browser"].get("env", []))
          and "password" not in json.dumps(cs["monitor"]["command"]).lower().replace("--healthcheck", ""))

    def milli(q):
        q = str(q)
        return int(q[:-1]) if q.endswith("m") else int(float(q) * 1000)

    def mib(q):
        q = str(q)
        return int(q[:-2]) if q.endswith("Mi") else int(q[:-2]) * 1024

    cpu = sum(milli(c["resources"]["requests"]["cpu"]) for c in cs.values())
    mem = sum(mib(c["resources"]["requests"]["memory"]) for c in cs.values())
    check("requests add up to 0.4 CPU and about 1 GiB", cpu == 400 and 1000 <= mem <= 1100, f"{cpu}m {mem}Mi")
    check("the Deployment carries a config checksum", "checksum/config" in spec["template"]["metadata"]["annotations"])

    cm = kind(docs, "ConfigMap")[0]["data"]
    cfg = json.loads(cm["config.json"])
    check("the script in the ConfigMap is files/monitor.py, byte for byte", cm["monitor.py"].rstrip("\n") == (CHART / "files" / "monitor.py").read_text().rstrip("\n"))
    check("the configuration: portal, pages, the page's own stay", cfg["portalUrl"] == "https://portal.example.com"
          and cfg["pages"] == [{"path": "/"}, {"path": "/dashboard?tab=1", "stay": 5}], str(cfg["pages"]))
    check("the sign-in selectors default to general ones", cfg["signIn"]["selectors"] == {
        "user": 'input[autocomplete="username"]', "password": 'input[type="password"]', "button": '[type="submit"]'})
    check("defaults: interval 600, end wait 10, stay 2, ready 2 s quiet and 20 s limit, backoff 5/15 (three attempts)",
          (cfg["intervalSeconds"], cfg["endWaitSeconds"], cfg["staySeconds"], cfg["ready"]["quietSeconds"], cfg["ready"]["timeoutSeconds"],
           cfg["signIn"]["backoffMinutes"]) == (600, 10, 2, 2, 20, [5, 15]))
    check("the error selector is empty by default and reaches the script", cfg["ready"]["errorSelector"] == "")
    check("the form origin defaults to the portal's own, with no start button",
          cfg["signIn"]["formOrigin"] == "https://portal.example.com" and cfg["signIn"]["startSelector"] == "")
    check("new values default as documented: no mark, no failed-request path, no callback path, en-US, user agent with the chart version",
          cfg["ready"]["userTimingMark"] == "" and cfg["ready"]["failedRequestPath"] == "" and cfg["signIn"]["callbackPath"] == ""
          and cfg["browserLanguage"] == "en-US" and cfg["userAgentSuffix"] == "KrateoPageMonitor/" + cfg["chartVersion"], str(cfg))
    check("the browser is started without component updates and Safe Browsing auto updates",
          {"--disable-component-update", "--safebrowsing-disable-auto-update", "--headless=new", "--no-first-run"} <= set(cfg["chromeArgs"]), str(cfg["chromeArgs"]))
    check("the browser may burst to 2 CPUs, the script to 200m", cs["browser"]["resources"]["limits"]["cpu"] == "2"
          and cs["monitor"]["resources"]["limits"]["cpu"] == "200m")
    check("the configuration holds file paths and no credential", cfg["signIn"]["userFile"] == "/secrets/signin/username"
          and cfg["signIn"]["passwordFile"] == "/secrets/signin/password")
    check("the slow retry defaults to 60 minutes and reaches the script", cfg["signIn"]["retryAfterMinutes"] == 60, str(cfg["signIn"]))
    check("no Alert by default", not kind(docs, "Alert"))

    # the network policy: by port
    np = kind(docs, "NetworkPolicy")[0]["spec"]
    check("NetworkPolicy: ingress and egress, no ingress rule", set(np["policyTypes"]) == {"Ingress", "Egress"} and "ingress" not in np)
    ports = [[(p["protocol"], p["port"]) for p in r["ports"]] for r in np["egress"]]
    check("egress: DNS and the portal's port (443 for https), to any address", ports == [[("UDP", 53), ("TCP", 53)], [("TCP", 443)]]
          and "to" not in np["egress"][1], str(ports))

rc, docs, _ = helm({"portalUrl": "http://portal.example.com:8080", "networkPolicy": {"portalCidrs": ["203.0.113.0/24"]},
                    "otlp": {"endpoint": "http://collector.example:4318"}})
np = kind(docs, "NetworkPolicy")[0]["spec"]["egress"] if rc == 0 else []
check("the portal's own port, narrowed by portalCidrs; the OTLP endpoint's port when set",
      rc == 0 and len(np) == 3 and np[1]["ports"] == [{"protocol": "TCP", "port": 8080}]
      and np[1]["to"] == [{"ipBlock": {"cidr": "203.0.113.0/24"}}] and np[2]["ports"] == [{"protocol": "TCP", "port": 4318}], str(np))
rc, docs, _ = helm({"signIn": {"formOrigin": "https://idp.example.com:8443", "startSelector": "#sso"},
                    "networkPolicy": {"formOriginCidrs": ["198.51.100.0/24"]}})
np = kind(docs, "NetworkPolicy")[0]["spec"]["egress"] if rc == 0 else []
cfg2 = json.loads(kind(docs, "ConfigMap")[0]["data"]["config.json"]) if rc == 0 else {}
check("a form origin on another port: its port too, narrowed by formOriginCidrs; the origin and the start button reach the script",
      rc == 0 and len(np) == 3 and np[2]["ports"] == [{"protocol": "TCP", "port": 8443}]
      and np[2]["to"] == [{"ipBlock": {"cidr": "198.51.100.0/24"}}]
      and cfg2["signIn"]["formOrigin"] == "https://idp.example.com:8443" and cfg2["signIn"]["startSelector"] == "#sso", str(np))
rc, docs, _ = helm({"ready": {"userTimingMark": "portal-ready", "failedRequestPath": "/api/"}, "signIn": {"callbackPath": "/auth"},
                    "browserLanguage": "de-DE", "userAgentSuffix": "Mon/1"})
cfg3 = json.loads(kind(docs, "ConfigMap")[0]["data"]["config.json"]) if rc == 0 else {}
check("mark, failed-request path, callback path, language and user agent reach the script",
      rc == 0 and cfg3["ready"]["userTimingMark"] == "portal-ready" and cfg3["ready"]["failedRequestPath"] == "/api/"
      and cfg3["signIn"]["callbackPath"] == "/auth" and cfg3["browserLanguage"] == "de-DE" and cfg3["userAgentSuffix"] == "Mon/1", str(cfg3))
refused("a callback path with a query", {"signIn": {"callbackPath": "/auth?x=1"}}, "callbackPath")
refused("a language that is not a language tag", {"browserLanguage": "en US;x"}, "browserLanguage")
rc, docs, _ = helm({"portalUrl": "http://portal.example.com"})
np = kind(docs, "NetworkPolicy")[0]["spec"]["egress"] if rc == 0 else []
check("http without a port is port 80", rc == 0 and np[1]["ports"] == [{"protocol": "TCP", "port": 80}], str(np))
rc, docs, _ = helm({"networkPolicy": {"enabled": False}})
check("networkPolicy.enabled=false renders none", rc == 0 and not kind(docs, "NetworkPolicy"))

# ---- the alert --------------------------------------------------------------------------------------------------------

rc, docs, err = helm({"alerting": {"enabled": True}, "intervalSeconds": 300})
al = kind(docs, "Alert")
check("alerting.enabled renders one Alert: no fully ready round in 3 intervals", rc == 0 and len(al) == 1
      and al[0]["spec"]["thresholdType"] == "below" and al[0]["spec"]["threshold"] == 1
      and "INTERVAL 900 SECOND" in al[0]["spec"]["where"] and "krateo.page.monitor.round" in al[0]["spec"]["where"]
      and "JSONExtractUInt(Body, 'ready') = JSONExtractUInt(Body, 'pages')" in al[0]["spec"]["where"], err[-300:] or str(al))

# The service name the alert looks for must be what the pod's annotation gives the collector: its k8sattributes takes service.name
# from the label app.kubernetes.io/instance BEFORE app.kubernetes.io/name, and through core-provider the instance is
# "<chart>-<8 characters>", so the annotation (applied after the labels) is what makes the two agree. Release name and nameOverride vary.
ANN = "resource.opentelemetry.io/service.name"
for label, vals, rel, want in (("default", {}, "pm", "krateo-page-monitor"),
                               ("nameOverride", {"nameOverride": "pagemon"}, "pm", "pagemon"),
                               ("a release name with an ending", {}, "krateo-page-monitor-a1b2c3d4", "krateo-page-monitor")):
    rc, docs, err = helm(dict(vals, alerting={"enabled": True}), release=rel)
    dep = kind(docs, "Deployment")[0] if rc == 0 else {}
    al = kind(docs, "Alert")
    ann = dep.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {}).get(ANN)
    check(f"{label}: the pod annotation {ANN} is {want!r} and the Alert's where names it", rc == 0 and ann == want and len(al) == 1
          and f"ServiceName IN ('{want}'," in al[0]["spec"]["where"], f"{ann!r} {err[-200:]}")
rc, docs, err = helm({"podAnnotations": {ANN: "mine"}})
check("podAnnotations may override the service name annotation", rc == 0
      and kind(docs, "Deployment")[0]["spec"]["template"]["metadata"]["annotations"].get(ANN) == "mine", err[-200:])
rc, docs, err = helm({"alerting": {"enabled": True}})
al = kind(docs, "Alert")
check("the Alert's interval is 15 minutes and `below 1` (HyperDX evaluates once per full interval; below is value < threshold)",
      rc == 0 and al[0]["spec"]["interval"] == "15m" and al[0]["spec"]["thresholdType"] == "below" and al[0]["spec"]["threshold"] == 1, err[-200:])

# ---- the chart's own files --------------------------------------------------------------------------------------------

chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
check("the Chart calls itself a monitoring user", "monitoring user" in chart["description"].lower()
      and "monitoring user" in chart["annotations"]["krateo.io/display-name"].lower())
schema = json.loads((CHART / "values.schema.json").read_text())
check("the schema is closed", schema["additionalProperties"] is False)

print(f"{'FAILED' if fails else 'OK'}: {fails} failed check(s)")
sys.exit(1 if fails else 0)
