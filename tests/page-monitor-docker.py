#!/usr/bin/env python3
"""krateo-page-monitor against the REAL browser image and a small fake portal (tests/page_monitor_portal.py).

The chart is rendered with helm; the test takes the rendered ConfigMap (the script and its configuration) and the rendered
Deployment (the image, the browser's environment, its command) and starts the two containers the way the pod does: the
browser, and the script in a second container of the same image sharing its network. Nothing of the chart's behaviour is
re-implemented here.

Scenarios (python3 tests/page-monitor-docker.py <repo-root> <scenario>):

  rounds    five pages: a fast one, one whose content arrives late, one that never finishes loading, one that answers 500 and
            one full of buttons and forms (traps). Two rounds. Asserts the result per page, ONE sign-in for both rounds, that
            no request but the sign-in's is anything but a GET and no trap was touched, that no page was left before it was
            ready and stayed `stay` seconds (the portal's own pagehide beacon says "abandoned"), that the password is nowhere
            (container logs, every process's command line and environment, docker inspect, the OTLP bodies), and the OTLP
            export.
  expiry    the session ends in the middle of a round: exactly ONE new sign-in, every page ready.
  password  a wrong password: the sign-in waits, tries again, stops after the last wait and tries nothing more while the
            Secret is unchanged; when the Secret is corrected the next round signs in.
  sso       the sign-in goes from the portal's page (a button) to an identity provider on ANOTHER origin, whose form takes the
            user name on one page and the password on the next, and back, with redirects as in OpenID Connect; the password is
            typed only there. When the portal's session ends while the provider still knows the person, the button is enough:
            no form, no typing.
  attention an extra page after the sign-in (terms) is not filled in: the result is sign_in_needs_attention with the page's
            path and nothing of its content, and it counts as a failed sign-in (the waiting times apply).
  origin    the portal's button leads to a look-alike at a THIRD address that shows the same form: nothing is typed there
            (unexpected_origin). And the form origin's own page moves to the look-alike a moment after the script looked at its
            address (a pause is injected at that point): the comparison directly before the field refuses. A mutant without that
            comparison alone (the loop's guard stays) must type the password there, which proves the guard and the test.
  script    a sign-in form on the portal that sends by script and keeps its fields for a moment: no false refusal, one POST.
  forget    a portal that forgets the session at once: a sign-in that is not kept counts as failed, with the waits, and with
            retryAfterMinutes 0 it stops.
  notkept   a sign-in that goes through but keeps no session: session_not_kept, with its waits.
  retry     the slow retry: a Secret that changes while the provider refuses it twice; refused for good (one try per step);
            a Secret that changes during the slow phase is tried at once.

Needs docker, helm and PyYAML. Exit 0 = every check passed.
"""
import json
import os
import pathlib
import secrets
import subprocess
import sys
import tempfile
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from page_monitor_portal import Idp, OtlpSink, Portal  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
SCENARIO = sys.argv[2] if len(sys.argv) > 2 else "rounds"
CHART = ROOT / "charts" / "krateo-page-monitor"
TAG = f"pm-{SCENARIO}-{secrets.token_hex(3)}"
USER = "monitor-user"
fails = 0


def check(what, ok, detail=""):
    global fails
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'} {what}" + (f" -- {detail}" if not ok and detail else ""), flush=True)


def sh(*args, ok=True, **kw):
    r = subprocess.run(args, capture_output=True, text=True, **kw)
    if ok and r.returncode:
        sys.exit(f"{' '.join(args[:3])}: {r.stderr[-2000:]}")
    return r


def fetch(image):
    """The browser image is large and comes from a public registry: only its download is tried again, never a scenario."""
    for attempt in (1, 2, 3):
        if sh("docker", "image", "inspect", image, ok=False).returncode == 0:
            return
        r = sh("docker", "pull", "-q", image, ok=False)
        if r.returncode == 0:
            return
        # a download address in the message is signed, so only its beginning is printed
        print(f"     the download of {image} failed (attempt {attempt} of 3): {r.stderr.strip().split('https://')[0][-200:]}", flush=True)
        if attempt < 3:
            time.sleep(20 * attempt)
    sys.exit(f"NOT RUN: {image} could not be downloaded in 3 attempts; this says nothing about the chart")


def render(values):
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(values, f)
    out = sh("helm", "template", "pm", str(CHART), "-f", f.name).stdout
    os.unlink(f.name)
    return [d for d in yaml.safe_load_all(out) if d]


class Pod:
    """The two containers of the rendered pod."""

    def __init__(self, docs, secret_dir, patch_config=None, patch_script=None, name=TAG):
        deploy = next(d for d in docs if d["kind"] == "Deployment")
        cm = next(d for d in docs if d["kind"] == "ConfigMap")
        cs = {c["name"]: c for c in deploy["spec"]["template"]["spec"]["containers"]}
        self.image = cs["browser"]["image"]
        fetch(self.image)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="pm-"))
        scripts, run_dir = self.tmp / "scripts", self.tmp / "run"
        scripts.mkdir()
        run_dir.mkdir()
        run_dir.chmod(0o777)
        cfg = json.loads(cm["data"]["config.json"])
        if patch_config:
            patch_config(cfg)
        script = cm["data"]["monitor.py"]
        if patch_script:
            script = patch_script(script)
        (scripts / "monitor.py").write_text(script)
        (scripts / "config.json").write_text(json.dumps(cfg))
        for p in scripts.iterdir():
            p.chmod(0o644)
        scripts.chmod(0o755)
        self.browser, self.monitor = f"{name}-browser", f"{name}-monitor"
        # The pod's command REPLACES the image's entrypoint, as a container's `command` does: --entrypoint, then the rest.
        def run(name, cname, extra):
            cmd = cs[cname]["command"]
            sh("docker", "run", "-d", "--name", name, "--user", "1200", "--cap-drop=ALL", "--security-opt=no-new-privileges",
               *extra, "--entrypoint", cmd[0], self.image, *cmd[1:], *cs[cname].get("args", []))

        run(self.browser, "browser", ["--shm-size=512m", "--add-host", "host.docker.internal:host-gateway"])
        run(self.monitor, "monitor", ["--read-only", f"--network=container:{self.browser}",
                                      "-v", f"{scripts}:/scripts:ro", "-v", f"{secret_dir}:/secrets/signin:ro", "-v", f"{run_dir}:/run/monitor"])

    def logs(self, name):
        r = sh("docker", "logs", name, ok=False)
        return r.stdout + r.stderr

    def lines(self):
        out = []
        for ln in self.logs(self.monitor).splitlines():
            if ln.startswith("{"):
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
        return out

    def events(self, event):
        return [r for r in self.lines() if r.get("event") == event]

    def dump(self):
        print("---- monitor log (tail)\n" + "\n".join(self.logs(self.monitor).splitlines()[-60:]), flush=True)
        print("---- browser log (tail)\n" + "\n".join(self.logs(self.browser).splitlines()[-30:]), flush=True)

    def blobs(self):
        """Everything the password could have reached, by name."""
        out = {"monitor logs": self.logs(self.monitor), "browser logs": self.logs(self.browser)}
        for name in (self.browser, self.monitor):
            out[f"docker inspect {name}"] = sh("docker", "inspect", name, ok=False).stdout
            r = sh("docker", "exec", name, "sh", "-c",
                   "cat /proc/[0-9]*/cmdline /proc/[0-9]*/environ 2>/dev/null | tr '\\000' '\\n'", ok=False)
            out[f"processes of {name}"] = r.stdout
        return out

    def remove(self):
        for n in (self.monitor, self.browser):
            sh("docker", "rm", "-f", n, ok=False)


def wait_for(pred, timeout, what):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(2)
    check(f"waited for {what}", False, f"not within {timeout} s")
    return False


def leaks(needles, blobs):
    return sorted({name for name, text in blobs.items() for n in needles if n in text})


def base_values(port, otlp_port, interval=60):
    return {
        "portalUrl": f"http://host.docker.internal:{port}",
        "intervalSeconds": interval,
        "endWaitSeconds": 3,
        "staySeconds": 1,
        "ready": {"busySelector": ".busy", "readySelector": "#content", "quietSeconds": 2, "timeoutSeconds": 12},
        "signIn": {"existingSecret": {"name": "signin"}},
        "otlp": {"endpoint": f"http://host.docker.internal:{otlp_port}"},
    }


def pages_of(round_id, pod):
    return {p["path"]: p for p in pod.events("krateo.page.monitor.page") if p["round"] == round_id}


def secret_dir(user, password):
    d = pathlib.Path(tempfile.mkdtemp(prefix="pm-secret-"))
    (d / "username").write_text(user, encoding="utf-8")
    (d / "password").write_text(password, encoding="utf-8")
    for p in d.iterdir():
        p.chmod(0o644)
    d.chmod(0o755)
    return d


def scenario_rounds():
    # quotes and a non-ASCII letter: a JSON line escapes them, and the scrub and the scan must know the escaped form too
    password = 'pw-"\u00fc\\-' + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    vals = base_values(port, oport)
    vals["pages"] = [{"path": p} for p in ("/p/fast", "/p/late", "/p/never", "/p/err500", "/p/spaerr", "/p/trap")]
    vals["ready"]["errorSelector"] = ".app-error"
    pod = Pod(render(vals), secret_dir(USER, password))
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 2, 420, "two rounds"):
            return pod
        time.sleep(4)  # the last page of the last round is left after the end wait: let its telemetry arrive
        r1, r2 = pod.events("krateo.page.monitor.round")[:2]
        for r in (r1, r2):
            pg = pages_of(r["round"], pod)
            res = {p: pg[p]["result"] for p in pg}
            check(f"round {r['round']}: the result of every page",
                  res == {"/p/fast": "ready", "/p/late": "ready", "/p/never": "timeout", "/p/err500": "error", "/p/spaerr": "error",
                         "/p/trap": "ready"},
                  str(res))
            check("the round line counts them", (r["pages"], r["ready"], r["failed"]) == (6, 3, 3), str(r))
            check("a page that answers 500 says so", pg.get("/p/err500", {}).get("detail") == "http_500", str(pg.get("/p/err500")))
            check("an error shown inside the application (the answer is 200) is an error when errorSelector names it",
                  pg.get("/p/spaerr", {}).get("detail") == "error_selector", str(pg.get("/p/spaerr")))
            check("content that arrives late is waited for (4 s of delay), and the 2 s of quiet are not in the duration",
                  3500 <= pg.get("/p/late", {}).get("durationMs", 0) < 5600, str(pg.get("/p/late")))
            check("a page that is there at once reports about its load time, not the quiet wait", pg.get("/p/fast", {}).get("durationMs", 99999) < 1500,
                  str(pg.get("/p/fast")))
            check("a page that never finishes ends at the timeout, not before", pg.get("/p/never", {}).get("durationMs", 0) >= 11500,
                  str(pg.get("/p/never")))
        logins = [ok for _, ok in portal.logins]
        check("ONE sign-in for two rounds", logins == [True], str(logins))
        check("no request but the sign-in's and the telemetry's is anything but a GET, and no trap was touched",
              portal.violations() == [], str(portal.violations()[:5]))
        # The portal's own browser telemetry, as a POST: every page the monitor counted as ready says "complete".
        for p in ("/p/fast", "/p/late", "/p/trap"):
            t = [x for x in portal.telemetry if x[1] == p]
            check(f"{p}: telemetry arrived for both rounds and says complete, never abandoned", len(t) >= 2 and all(x[2] == "complete" for x in t),
                  str([(x[1], x[2]) for x in t]))
        check("control: a page left unfinished says abandoned (the telemetry can tell)",
              any(x[1] == "/p/never" for x in portal.telemetry) and all(x[2] == "abandoned" for x in portal.telemetry if x[1] == "/p/never"),
              str([(x[1], x[2]) for x in portal.telemetry if x[1] == "/p/never"]))
        late = [x for x in portal.telemetry if x[1] == "/p/late"]
        check("a page is left after it was ready AND stayed (stay 1 s)", bool(late) and all(900 <= x[4] - x[3] <= 5000 for x in late),
              str([x[4] - x[3] for x in late]))
        fast = [x for x in portal.telemetry if x[1] == "/p/fast"]
        check("a page that was ready at once is left only after the quiet period and the stay (2 s + 1 s)",
              bool(fast) and all(2500 <= x[4] - x[3] <= 8000 for x in fast), str([x[4] - x[3] for x in fast]))
        trap = [x for x in portal.telemetry if x[1] == "/p/trap"]
        check("the last page of a round waits out endWaitSeconds before it is left (quiet 2 + stay 1 + end wait 3)",
              bool(trap) and all(5000 <= x[4] - x[3] <= 14000 for x in trap), str([x[4] - x[3] for x in trap]))
        recs = sink.records()
        check("the result is exported as OTLP logs (page and round lines)",
              sum(r["event"] == "krateo.page.monitor.round" for r in recs) >= 2
              and any(r["event"] == "krateo.page.monitor.page" for r in recs), str(len(recs)))
        check("the OTLP request is a POST to /v1/logs", all(p == "/v1/logs" for p, _ in sink.bodies), str({p for p, _ in sink.bodies}))
        blobs = pod.blobs()
        blobs["otlp bodies"] = "\n".join(b for _, b in sink.bodies)
        needles = [password, json.dumps(password)[1:-1], json.dumps(password, ensure_ascii=False)[1:-1]]
        check("control: the scan finds a planted password, raw and as a JSON line writes it",
              leaks(needles, {"raw": f"x {password} y", "esc": f"x {needles[1]} y"}) == ["esc", "raw"])
        check("the password is nowhere (logs, processes, environment, inspect, OTLP), raw or escaped", leaks(needles, blobs) == [],
              str(leaks(needles, blobs)))
        print("user agents seen:", sorted(portal.user_agents), flush=True)
    finally:
        portal.stop()
        sink.stop()
    return pod


def scenario_expiry():
    password = "pw-" + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    vals = base_values(port, oport)
    vals["pages"] = [{"path": p} for p in ("/p/a", "/p/b", "/p/c")]
    portal.expire_on = "/p/b"
    pod = Pod(render(vals), secret_dir(USER, password))
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 2, 360, "two rounds"):
            return pod
        r1, r2 = pod.events("krateo.page.monitor.round")[:2]
        for r in (r1, r2):
            pg = pages_of(r["round"], pod)
            check(f"round {r['round']}: every page ready", {p: pg[p]["result"] for p in pg} == {"/p/a": "ready", "/p/b": "ready", "/p/c": "ready"},
                  str(pg))
        logins = [ok for _, ok in portal.logins]
        check("the session ended in the middle of round one: exactly ONE new sign-in (two in all, none in round two)",
              logins == [True, True], str(logins))
        check("read only", portal.violations() == [], str(portal.violations()[:5]))
    finally:
        portal.stop()
        sink.stop()
    return pod


def scenario_password():
    good = "pw-" + secrets.token_hex(12)
    wrong = "wrong-" + secrets.token_hex(12)
    portal, sink = Portal(USER, good), OtlpSink()
    port, oport = portal.start(), sink.start()
    secret = secret_dir(USER, wrong)
    vals = base_values(port, oport)
    vals["pages"] = [{"path": "/p/a"}]
    vals["ready"]["timeoutSeconds"] = 5
    vals["signIn"]["backoffMinutes"] = [0.05, 0.05]
    vals["signIn"]["retryAfterMinutes"] = 0  # these tests are about the stop; the slow retry has its own scenario

    def patch(cfg):  # only the pace: the chart's own guard (at least 60) is a render test
        cfg["intervalSeconds"] = 10

    pod = Pod(render(vals), secret, patch)
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 6, 420, "six rounds"):
            return pod
        attempts = [ok for _, ok in portal.logins]
        check("a wrong password is tried three times (two waits, then one last try)", attempts == [False] * 3, str(attempts))
        sig = [(x["result"], x.get("attempts")) for x in pod.events("krateo.page.monitor.signin")]
        check("the sign-in events: two refusals with a wait, then stopped", sig[:3] == [("failed", 1), ("failed", 2), ("stopped", 3)], str(sig))
        last = pod.events("krateo.page.monitor.round")[-1]
        check("the round says the sign-in stopped", last["signIn"] == "stopped" and last["ready"] == 0, str(last))
        check("nothing but GETs", portal.violations() == [], str(portal.violations()[:5]))
        n = len(portal.logins)
        (secret / "password").write_text(good)
        if not wait_for(lambda: any(r["ready"] == 1 for r in pod.events("krateo.page.monitor.round")), 120, "a ready round after the Secret changed"):
            return pod
        attempts = [ok for _, ok in portal.logins]
        check("when the Secret changes the next round signs in, once", attempts == [False] * 3 + [True] and len(attempts) == n + 1, str(attempts))
        blobs = pod.blobs()
        blobs["otlp bodies"] = "\n".join(b for _, b in sink.bodies)
        check("neither password is anywhere", leaks([good, wrong], blobs) == [], str(leaks([good, wrong], blobs)))
    finally:
        portal.stop()
        sink.stop()
    return pod


def sso_values(port, oport, idp, pages):
    vals = base_values(port, oport)
    vals["pages"] = [{"path": p} for p in pages]
    vals["signIn"].update({"startSelector": "#sso", "formOrigin": idp.url()})
    return vals


def scenario_sso():
    password = "pw-" + secrets.token_hex(12)
    portal, sink, idp = Portal(USER, password), OtlpSink(), Idp(USER, password, two_step=True)
    port, oport, _ = portal.start(), sink.start(), idp.start()
    portal.sso_target = idp.url()
    portal.both = True  # the sign-in page shows its own form AND the button: the form is ignored, only the button counts
    portal.slow_return = 3  # and the sign-in path is shown again for 3 s while the code is exchanged
    portal.expire_on = "/p/b"
    pod = Pod(render(sso_values(port, oport, idp, ["/p/a", "/p/b", "/p/c"])), secret_dir(USER, password))
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 2, 420, "two rounds"):
            return pod
        for r in pod.events("krateo.page.monitor.round")[:2]:
            pg = pages_of(r["round"], pod)
            check(f"round {r['round']}: every page ready", {p: pg[p]["result"] for p in pg} == {"/p/a": "ready", "/p/b": "ready", "/p/c": "ready"},
                  str(pg))
        posts = [path for _, path, _ in idp.posts]
        check("the provider's form took the user name, then the password, ONCE", posts == ["/idp/user", "/idp/password"], str(posts))
        check("the portal's session ended while the provider still knew the person: the button was enough (two returns, one form)",
              [ok for _, ok in portal.callbacks] == [True, True], str(portal.callbacks))
        check("nothing was typed at the portal, which also shows a form of its own (ignored: only the button counts)",
              portal.logins == [] and portal.violations() == [], str(portal.violations()[:5]))
        sig = [x["result"] for x in pod.events("krateo.page.monitor.signin")]
        check("the sign-in path shown again while the code is exchanged is a wait, not a failure", sig == ["ok", "ok"], str(sig))
        blobs = pod.blobs()
        blobs["otlp bodies"] = "\n".join(b for _, b in sink.bodies)
        check("the password is nowhere", leaks([password], blobs) == [], str(leaks([password], blobs)))
    finally:
        portal.stop()
        sink.stop()
        idp.stop()
    return pod


def scenario_attention():
    password = "pw-" + secrets.token_hex(12)
    portal, sink, idp = Portal(USER, password), OtlpSink(), Idp(USER, password, two_step=True, terms=True)
    port, oport, _ = portal.start(), sink.start(), idp.start()
    portal.sso_target = idp.url()
    vals = sso_values(port, oport, idp, ["/p/a"])
    vals["ready"]["timeoutSeconds"] = 5
    vals["signIn"]["backoffMinutes"] = [0.05, 0.05]
    vals["signIn"]["retryAfterMinutes"] = 0  # the stricter behaviour: stop until the Secret changes

    def patch(cfg):
        cfg["intervalSeconds"] = 10

    pod = Pod(render(vals), secret_dir(USER, password), patch)
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 6, 420, "six rounds"):
            return pod
        sig = pod.events("krateo.page.monitor.signin")
        check("an extra page after the sign-in is reported with its path, and counts as a failed sign-in with a wait",
              bool(sig) and sig[0]["result"] == "sign_in_needs_attention" and sig[0]["path"] == "/idp/terms" and sig[0]["attempts"] == 1
              and sig[0]["waitMinutes"] == 0.05, str(sig[:1]))
        first = [p for p in pod.events("krateo.page.monitor.page")][0]
        check("the page's result is sign_in_needs_attention", first["result"] == "sign_in_needs_attention", str(first))
        check("three attempts, then stopped until the Secret changes", [x["result"] for x in sig[:3]] ==
              ["sign_in_needs_attention", "sign_in_needs_attention", "stopped"], str([x["result"] for x in sig]))
        check("the form was filled in three times and no more (two posts each)", len(idp.posts) == 6, str(idp.posts and [p for _, p, _ in idp.posts]))
        log = pod.logs(pod.monitor)
        check("nothing of the extra page's content is in the log", "Please read" not in log and "New terms" not in log)
    finally:
        portal.stop()
        sink.stop()
        idp.stop()
    return pod


def scenario_script():
    password = "pw-" + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    portal.script_form = True  # sends by script; the fields stay visible for 2.5 s after the submit
    vals = base_values(port, oport)
    vals["pages"] = [{"path": "/p/a"}, {"path": "/p/b"}]
    pod = Pod(render(vals), secret_dir(USER, password))
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 1, 300, "a round"):
            return pod
        r = pod.events("krateo.page.monitor.round")[0]
        check("a form that sends by script is no false refusal: both pages ready", (r["ready"], r["failed"]) == (2, 0), str(r))
        check("the form was submitted once", [ok for _, ok in portal.logins] == [True], str(portal.logins))
        check("no failed sign-in was reported", all(x["result"] == "ok" for x in pod.events("krateo.page.monitor.signin")),
              str(pod.events("krateo.page.monitor.signin")))
    finally:
        portal.stop()
        sink.stop()
    return pod


def scenario_forget():
    password = "pw-" + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    portal.forget = True  # the sign-in "works", and the session is gone at once
    vals = base_values(port, oport)
    vals["pages"] = [{"path": "/p/a"}, {"path": "/p/b"}]
    vals["ready"]["timeoutSeconds"] = 5
    vals["signIn"]["backoffMinutes"] = [0.05, 0.05]
    vals["signIn"]["retryAfterMinutes"] = 0

    def patch(cfg):
        cfg["intervalSeconds"] = 10

    pod = Pod(render(vals), secret_dir(USER, password), patch)
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 6, 420, "six rounds"):
            return pod
        sig = [(x["result"], x.get("attempts"), x.get("reason")) for x in pod.events("krateo.page.monitor.signin") if x["result"] != "ok"]
        check("a sign-in that is not kept counts as failed, with its waits, and then stops",
              [(r, n) for r, n, _ in sig[:3]] == [("failed", 1), ("failed", 2), ("stopped", 3)]
              and all(x[2] in ("session_not_kept", "rejected") for x in sig[:2]), str(sig))
        check("three sign-ins in all, not one per page and round, and none later (retryAfterMinutes 0 keeps the stop)",
              len(portal.logins) == 3, str(portal.logins))
        check("the round line says stopped", any(r["signIn"] == "stopped" for r in pod.events("krateo.page.monitor.round")),
              str([r["signIn"] for r in pod.events("krateo.page.monitor.round")]))
        check("and no slow_retry was ever written", not [x for x in pod.events("krateo.page.monitor.signin") if x["result"] == "slow_retry"])
    finally:
        portal.stop()
        sink.stop()
    return pod


def scenario_origin():
    password = "pw-" + secrets.token_hex(12)

    hook_url = [""]

    def run(label, patch_script, bounce):
        portal, sink = Portal(USER, password), OtlpSink()
        real, third = Idp(USER, password), Idp(USER, password, accept=False)
        port, oport, _, _ = portal.start(), sink.start(), real.start(), third.start()
        if bounce:  # the form origin's page moves to the look-alike a moment after the script looked at its address
            real.bounce_to = third.url()
            portal.sso_target = real.url()
        else:  # the portal's button leads straight to the look-alike
            portal.sso_target = third.url()
        hook_url[0] = real.url()
        vals = sso_values(port, oport, real, ["/p/a"])  # the form origin is the REAL provider
        vals["signIn"]["timeoutSeconds"] = 20
        pod = Pod(render(vals), secret_dir(USER, password), patch_script=patch_script, name=f"{TAG}-{label}")
        try:
            wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 1, 240, f"a round ({label})")
            time.sleep(2)
            return pod, third, pod.events("krateo.page.monitor.page"), pod.events("krateo.page.monitor.signin")
        finally:
            portal.stop()
            sink.stop()
            real.stop()
            third.stop()

    def hook(script):  # a test hook between the loop's look at the address and the lookup of the fields: no waiting, no timer
        # It asks the fake provider to bounce (a request to a control path) and reloads the page the loop just looked at; the
        # provider then sends the browser to the look-alike. The loop has already seen the real address, so only the
        # comparison directly before the field can still refuse.
        assert "# AFTER-LOOP-LOOK" in script, "the hook marker is not where the test looks for it"
        return script.replace("# AFTER-LOOP-LOOK", "urllib.request.urlopen(HOOK_URL + '/__control/bounce', timeout=10).read(); "
                              "d.navigate(d.current_url()); where = self.where(d.current_url())", 1).replace(
            "\nimport sys\n", "\nimport sys\nHOOK_URL = %r\n" % hook_url[0], 1)

    def no_field_guard(script):  # the comparison directly before each field removed; the loop's guard stays
        old = "if self.origin_of(cur) != self.form_origin:  # FORM-ORIGIN-COMPARISON"
        assert old in script, "the origin comparison is not where the test looks for it"
        return hook(script).replace(old, "if False:  # MUTANT: no comparison")

    pod, third, pages, sig = run("direct", None, False)
    check("a look-alike form at a third address: the page's result is unexpected_origin", bool(pages) and pages[0]["result"] == "unexpected_origin", str(pages[:1]))
    check("nothing at all was typed there (neither the user name nor the password)", third.posts == [] and not third.typed(password) and not third.typed(USER),
          str(third.posts))
    check("the refused sign-in counts as failed (a wait)", bool(sig) and sig[0]["result"] == "unexpected_origin", str(sig[:1]))
    pod.dump() if fails else None
    pod.remove()

    pod, third, pages, sig = run("moved", hook, True)
    check("the page moved to the look-alike AFTER the loop's look: the comparison before the field refuses, nothing typed",
          bool(pages) and pages[0]["result"] == "unexpected_origin" and third.posts == [], str((pages[:1], third.posts)))
    pod.dump() if fails else None
    pod.remove()

    pod, third, pages, sig = run("mutant", no_field_guard, True)
    check("the mutant WITHOUT the comparison before the field types the password into the look-alike (the test can see it)", third.typed(password),
          str(third.posts))
    pod.remove()
    return None


def scenario_requests():
    """Open data requests, failed data requests, XPath selectors and the browser's language, in one pod."""
    password = "pw-" + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    vals = base_values(port, oport)
    vals["pages"] = [{"path": p} for p in ("/p/fast", "/p/slowapi", "/p/stream", "/p/fail", "/p/xp")]
    vals["ready"].update({"busySelector": "xpath=//*[@class='busy' or normalize-space(text())='Please wait']",
                          "failedRequestPath": "/api/", "timeoutSeconds": 20})
    vals["browserLanguage"] = "de-DE"
    vals["userAgentSuffix"] = "PageMonitorTest/9"
    pod = Pod(render(vals), secret_dir(USER, password))
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 1, 300, "a round"):
            return pod
        time.sleep(4)
        r = pod.events("krateo.page.monitor.round")[0]
        pg = pages_of(r["round"], pod)
        check("every page is ready, the endless event stream and the slow request included",
              {p: pg[p]["result"] for p in pg} == {p: "ready" for p in ("/p/fast", "/p/slowapi", "/p/stream", "/p/fail", "/p/xp")}, str(pg))
        check("the counter was available (no 'unavailable' line)",
              not [x for x in pod.events("krateo.page.monitor.session") if x.get("result") == "open_request_counter_unavailable"])
        check("a page with a 5 s data request is ready only after it (not left after 2 quiet seconds)",
              pg.get("/p/slowapi", {}).get("durationMs", 0) >= 4800, str(pg.get("/p/slowapi")))
        for p in ("/p/slowapi", "/p/stream", "/p/fast"):
            tl = [x for x in portal.telemetry if x[1] == p]
            check(f"{p}: the portal's own telemetry says complete, never abandoned", bool(tl) and all(x[2] == "complete" for x in tl),
                  str([(x[1], x[2]) for x in tl]))
        check("a page with an endless event stream became ready (it did not wait for the stream)",
              pg.get("/p/stream", {}).get("durationMs", 99999) < 6000, str(pg.get("/p/stream")))
        check("a busy marker known only by its text (XPath) is waited for (3 s)", pg.get("/p/xp", {}).get("durationMs", 0) >= 2800, str(pg.get("/p/xp")))
        f = pg.get("/p/fail", {})
        check("failed data requests are counted by status, no address; the page stays ready (/other/x is outside failedRequestPath)",
              f.get("result") == "ready" and f.get("failedRequests") == 3 and f.get("failedByStatus") == {"404": 2, "500": 1}, str(f))
        check("a page without failures says 0", pg.get("/p/fast", {}).get("failedRequests") == 0, str(pg.get("/p/fast")))
        check("the page's line carries no address of a failed request", "missing" not in json.dumps(f) and "boom" not in json.dumps(f), str(f))
        check("the browser's language is the value", bool(portal.languages) and all(l.startswith("de-DE") for l in portal.languages if l),
              str(portal.languages))
        check("the user agent carries the text of the value", any("PageMonitorTest/9" in u for u in portal.user_agents), str(portal.user_agents))
        check("nothing but GETs (and the sign-in and telemetry POSTs)", portal.violations() == [], str(portal.violations()[:5]))
    finally:
        portal.stop()
        sink.stop()
    return pod


def scenario_mark():
    password = "pw-" + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    vals = base_values(port, oport)
    vals["pages"] = [{"path": p} for p in ("/p/mark", "/p/markerr", "/p/fast")]
    vals["ready"]["userTimingMark"] = "portal-ready"
    pod = Pod(render(vals), secret_dir(USER, password))
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 1, 300, "a round"):
            return pod
        pg = pages_of(pod.events("krateo.page.monitor.round")[0]["round"], pod)
        m, e = pg.get("/p/mark", {}), pg.get("/p/markerr", {})
        check("a page with the portal's mark (outcome ready) is ready when the mark exists (set after 3 s)",
              m.get("result") == "ready" and 2800 <= m.get("durationMs", 0) < 6000, str(m))
        check("its numeric detail.errored is written into the line", m.get("portalErrored") == 2, str(m))
        check("a mark whose outcome is not ready is an error with the outcome as detail",
              e.get("result") == "error" and e.get("detail") == "outcome_denied", str(e))
        check("a page that never sets the mark is not ready (timeout), the quiet rule is not used with a mark",
              pg.get("/p/fast", {}).get("result") == "timeout", str(pg.get("/p/fast")))
    finally:
        portal.stop()
        sink.stop()
    return pod


def scenario_callback():
    password = "pw-" + secrets.token_hex(12)

    def run(label, work):
        portal, sink, idp = Portal(USER, password), OtlpSink(), Idp(USER, password)
        port, oport, _ = portal.start(), sink.start(), idp.start()
        portal.sso_target = idp.url()
        portal.callback_path, portal.callback_work = "/auth", work
        vals = sso_values(port, oport, idp, ["/p/a"])
        vals["signIn"].update({"callbackPath": "/auth", "timeoutSeconds": 15})
        pod = Pod(render(vals), secret_dir(USER, password), name=f"{TAG}-{label}")
        try:
            wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 1, 240, f"a round ({label})")
            return pod, pod.events("krateo.page.monitor.page"), pod.events("krateo.page.monitor.signin")
        finally:
            portal.stop()
            sink.stop()
            idp.stop()

    pod, pages, sig = run("works", 3)
    check("a callback page that works for 3 s and then goes on: the sign-in is ok and the page ready",
          bool(sig) and sig[0]["result"] == "ok" and bool(pages) and pages[0]["result"] == "ready", str((sig[:1], pages[:1])))
    pod.dump() if fails else None
    pod.remove()
    pod, pages, sig = run("stays", None)
    check("a callback page that never goes on: failed sign-in, reason callback_not_completed",
          bool(sig) and sig[0]["result"] == "failed" and "callback_not_completed" in json.dumps(sig[0]), str(sig[:1]))
    pod.dump() if fails else None
    pod.remove()
    return None


def scenario_notkept():
    """The portal accepts the sign-in and lands on a public page, but keeps no session: the first protected page asks again.
    That is a failed sign-in of its own (session_not_kept), with its waits, and it must not repeat once per page."""
    password = "pw-" + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    portal.forget = True
    portal.public_root = True
    vals = base_values(port, oport)
    vals["pages"] = [{"path": "/p/a"}, {"path": "/p/b"}]
    vals["ready"]["timeoutSeconds"] = 5
    vals["signIn"]["backoffMinutes"] = [0.05, 0.05]
    vals["signIn"]["retryAfterMinutes"] = 0

    def patch(cfg):
        cfg["intervalSeconds"] = 10

    pod = Pod(render(vals), secret_dir(USER, password), patch)
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 6, 420, "six rounds"):
            return pod
        sig = [(x["result"], x.get("attempts"), x.get("reason")) for x in pod.events("krateo.page.monitor.signin") if x["result"] != "ok"]
        check("a sign-in that went through but is not kept is session_not_kept, with its waits, and then stops",
              sig[:3] == [("failed", 1, "session_not_kept"), ("failed", 2, "session_not_kept"), ("stopped", 3, "session_not_kept")], str(sig))
        check("three sign-ins in all: not one per page, round or retry", len(portal.logins) == 3, str(portal.logins))
        pg = pod.events("krateo.page.monitor.page")
        check("the pages of the failed rounds are signed_out, not errors", bool(pg) and all(x["result"] == "signed_out" for x in pg), str(pg[:3]))
    finally:
        portal.stop()
        sink.stop()
    return pod


def scenario_retry():
    """The account's password renews itself: the Secret changes first, the provider follows later. Short minutes stand in for
    a clock: backoffMinutes 0.05 (3 s) and retryAfterMinutes 0.1 to 0.2 (6 to 12 s) are set in the script's own configuration, which the
    chart's guard (0 or at least 15) would refuse in a render."""
    password = "pw-" + secrets.token_hex(12)

    def start(label, retry, wrong=False):
        portal, sink = Portal(USER, password), OtlpSink()
        port, oport = portal.start(), sink.start()
        vals = base_values(port, oport)
        vals["pages"] = [{"path": "/p/a"}, {"path": "/p/b"}]
        vals["ready"]["timeoutSeconds"] = 5
        vals["signIn"]["backoffMinutes"] = [0.05, 0.05]
        sd = secret_dir(USER, "wrong-" + secrets.token_hex(6) if wrong else password)

        def patch(cfg):
            cfg["intervalSeconds"] = 10
            cfg["signIn"]["retryAfterMinutes"] = retry

        return portal, sink, sd, Pod(render(vals), sd, patch, name=f"{TAG}-{label}")

    def rounds(pod, n, what):
        return wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= n, 300, what)

    def states(pod):
        return [r["signIn"] for r in pod.events("krateo.page.monitor.round")]

    # (1) the Secret changes; the provider refuses the new password twice and then takes it
    portal, sink, sd, pod = start("a", 0.1)
    try:
        if rounds(pod, 1, "a first round"):
            portal.password = password + "-new"
            portal.refuse_good = 2
            (sd / "password").write_text(portal.password, encoding="utf-8")
            portal.sessions.clear()
            if rounds(pod, 6, "six rounds"):
                oks = [ok for _, ok in portal.logins]
                check("(1) the new password is refused twice, then accepted at the third try, and nothing was tried in between",
                      oks == [True, False, False, True], str(oks))
                check("(1) signed in again: the later rounds have every page ready",
                      all(r["ready"] == 2 for r in pod.events("krateo.page.monitor.round")[-1:]), str(pod.events("krateo.page.monitor.round")[-1:]))
    finally:
        portal.stop()
        sink.stop()
    pod.dump() if fails else None
    pod.remove()

    # (2) refused for good: three attempts, then exactly one per retryAfterMinutes, never two in a round
    portal, sink, sd, pod = start("b", 0.2, wrong=True)
    try:
        if wait_for(lambda: len(portal.logins) >= 6, 300, "six attempts"):
            t = [x for x, _ in portal.logins]
            gaps = [round(b - a, 1) for a, b in zip(t[2:], t[3:])]
            check("(2) after the third attempt, one per retryAfterMinutes (12 s): none closer than that", all(g >= 11.5 for g in gaps), str(gaps))
            check("(2) and none much later (a round is 10 s)", all(g <= 30 for g in gaps), str(gaps))
            sig = pod.events("krateo.page.monitor.signin")
            slow = [x for x in sig if x["result"] == "slow_retry"]
            check("(2) the third failure is written slow_retry with attempts, last and waitMinutes, not stopped",
                  bool(slow) and slow[0].get("attempts") == 3 and "last" in slow[0] and slow[0].get("waitMinutes") == 0.2
                  and not [x for x in sig if x["result"] == "stopped"], str(sig[:5]))
            check("(2) the round line says slow_retry", "slow_retry" in states(pod), str(states(pod)))
            rl = pod.events("krateo.page.monitor.round")
            check("(2) never more than one attempt per round", len(portal.logins) <= len(rl) + 1, str((len(portal.logins), len(rl))))
    finally:
        portal.stop()
        sink.stop()
    pod.dump() if fails else None
    pod.remove()

    # (4) a Secret that changes during the slow phase is tried at once, long before the slow wait is over (30 minutes here)
    portal, sink, sd, pod = start("c", 30, wrong=True)
    try:
        if wait_for(lambda: "slow_retry" in states(pod), 300, "the slow phase"):
            n = len(portal.logins)
            (sd / "password").write_text(password, encoding="utf-8")
            wait_for(lambda: len(portal.logins) > n, 60, "a try after the change")
            check("(4) the changed Secret was tried at once and the sign-in worked", [ok for _, ok in portal.logins][n:][:1] == [True],
                  str(portal.logins))
            rounds(pod, len(pod.events("krateo.page.monitor.round")) + 1, "one more round")
            check("(4) the next round is signed in again", pod.events("krateo.page.monitor.round")[-1]["signIn"] == "ok",
                  str(states(pod)))
    finally:
        portal.stop()
        sink.stop()
    pod.dump() if fails else None
    pod.remove()
    return None


def main():
    pod = {"rounds": scenario_rounds, "expiry": scenario_expiry, "password": scenario_password, "sso": scenario_sso,
           "attention": scenario_attention, "origin": scenario_origin, "script": scenario_script, "forget": scenario_forget,
           "requests": scenario_requests, "mark": scenario_mark, "callback": scenario_callback,
           "retry": scenario_retry, "notkept": scenario_notkept}[SCENARIO]()
    if fails and pod:
        pod.dump()
    if pod:
        pod.remove()
    print(f"{'FAILED' if fails else 'OK'}: {fails} failed check(s)", flush=True)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
