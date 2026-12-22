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

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from page_monitor_portal import OtlpSink, Portal  # noqa: E402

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


def render(values):
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(values, f)
    out = sh("helm", "template", "pm", str(CHART), "-f", f.name).stdout
    os.unlink(f.name)
    return [d for d in yaml.safe_load_all(out) if d]


class Pod:
    """The two containers of the rendered pod."""

    def __init__(self, docs, secret_dir, patch_config=None):
        deploy = next(d for d in docs if d["kind"] == "Deployment")
        cm = next(d for d in docs if d["kind"] == "ConfigMap")
        cs = {c["name"]: c for c in deploy["spec"]["template"]["spec"]["containers"]}
        self.image = cs["browser"]["image"]
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="pm-"))
        scripts, run = self.tmp / "scripts", self.tmp / "run"
        scripts.mkdir()
        run.mkdir()
        run.chmod(0o777)
        cfg = json.loads(cm["data"]["config.json"])
        if patch_config:
            patch_config(cfg)
        (scripts / "monitor.py").write_text(cm["data"]["monitor.py"])
        (scripts / "config.json").write_text(json.dumps(cfg))
        for p in scripts.iterdir():
            p.chmod(0o644)
        scripts.chmod(0o755)
        self.browser, self.monitor = f"{TAG}-browser", f"{TAG}-monitor"
        env = []
        for e in cs["browser"]["env"]:
            env += ["-e", f"{e['name']}={e['value']}"]
        sh("docker", "run", "-d", "--name", self.browser, "--user", "1200", "--shm-size=512m", "--cap-drop=ALL",
           "--security-opt=no-new-privileges", "--add-host", "host.docker.internal:host-gateway", *env, self.image)
        sh("docker", "run", "-d", "--name", self.monitor, "--user", "1200", "--cap-drop=ALL", "--read-only",
           "--security-opt=no-new-privileges", f"--network=container:{self.browser}",
           "-v", f"{scripts}:/scripts:ro", "-v", f"{secret_dir}:/secrets/signin:ro", "-v", f"{run}:/run/monitor",
           self.image, *cs["monitor"]["command"])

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


def scenario_rounds():
    password = "pw-" + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    secret = pathlib.Path(tempfile.mkdtemp(prefix="pm-secret-"))
    (secret / "username").write_text(USER)
    (secret / "password").write_text(password)
    for p in secret.iterdir():
        p.chmod(0o644)
    secret.chmod(0o755)
    vals = base_values(port, oport)
    vals["pages"] = [{"path": p} for p in ("/p/fast", "/p/late", "/p/never", "/p/err500", "/p/trap")]
    pod = Pod(render(vals), secret)
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 2, 420, "two rounds"):
            return pod
        time.sleep(4)  # the last page of the last round is left after the end wait: let its beacon arrive
        r1, r2 = pod.events("krateo.page.monitor.round")[:2]
        for r in (r1, r2):
            pg = pages_of(r["round"], pod)
            res = {p: pg[p]["result"] for p in pg}
            check(f"round {r['round']}: the result of every page",
                  res == {"/p/fast": "ready", "/p/late": "ready", "/p/never": "timeout", "/p/err500": "error", "/p/trap": "ready"},
                  str(res))
            check("the round line counts them", (r["pages"], r["ready"], r["failed"]) == (5, 3, 2), str(r))
            check("a page that answers 500 says so", pg.get("/p/err500", {}).get("detail") == "http_500", str(pg.get("/p/err500")))
            check("content that arrives late is waited for (4 s of delay)", 3500 <= pg.get("/p/late", {}).get("durationMs", 0) < 11000,
                  str(pg.get("/p/late")))
            check("a page that never finishes ends at the timeout, not before", pg.get("/p/never", {}).get("durationMs", 0) >= 11500,
                  str(pg.get("/p/never")))
        logins = [ok for _, ok in portal.logins]
        check("ONE sign-in for two rounds", logins == [True], str(logins))
        check("no request but the sign-in's is anything but a GET, and no trap was touched", portal.violations() == [],
              str(portal.violations()[:5]))
        pages = [p for p in ("/p/fast", "/p/late", "/p/trap")]
        for p in pages:
            h = [x for x in portal.hides if x[1] == p]
            check(f"{p}: left {len(h)} times, never before it was ready", len(h) >= 2 and all(x[2] for x in h), str(h))
        late_ready = [t for t, p in portal.ready if p == "/p/late"]
        late_hide = [t for t, p, _ in portal.hides if p == "/p/late"]
        stay_ok = bool(late_ready) and all(any(2.8 <= h - r <= 9 for h in late_hide) for r in late_ready)
        check("a page is left after it stayed (the stay is kept)", stay_ok, f"{late_ready} {late_hide}")
        never = [x for x in portal.hides if x[1] == "/p/never"]
        check("control: the portal's beacon does see a page left unfinished as abandoned", bool(never) and not any(x[2] for x in never),
              str(never))
        # the last page of a round is left only after the end wait
        trap_hide = [t for t, p, _ in portal.hides if p == "/p/trap"]
        trap_ready = [t for t, p in portal.ready if p == "/p/trap"]
        check("the last page waits out endWaitSeconds before it is left",
              bool(trap_ready) and all(any(5.0 <= h - r <= 14 for h in trap_hide) for r in trap_ready), f"{trap_ready} {trap_hide}")
        # OTLP
        recs = sink.records()
        check("the result is exported as OTLP logs (page and round lines)",
              sum(r["event"] == "krateo.page.monitor.round" for r in recs) >= 2
              and any(r["event"] == "krateo.page.monitor.page" for r in recs), str(len(recs)))
        check("the OTLP request is a POST to /v1/logs", all(p == "/v1/logs" for p, _ in sink.bodies), str({p for p, _ in sink.bodies}))
        # the password
        blobs = pod.blobs()
        blobs["otlp bodies"] = "\n".join(b for _, b in sink.bodies)
        check("control: the scan finds a planted password", leaks([password], {"planted": f"x {password} y"}) == ["planted"])
        check("the password is nowhere (logs, processes, environment, inspect, OTLP)", leaks([password], blobs) == [],
              str(leaks([password], blobs)))
        print("user agents seen:", sorted(portal.user_agents), flush=True)
    finally:
        portal.stop()
        sink.stop()
    return pod


def scenario_expiry():
    password = "pw-" + secrets.token_hex(12)
    portal, sink = Portal(USER, password), OtlpSink()
    port, oport = portal.start(), sink.start()
    secret = pathlib.Path(tempfile.mkdtemp(prefix="pm-secret-"))
    (secret / "username").write_text(USER)
    (secret / "password").write_text(password)
    for p in secret.iterdir():
        p.chmod(0o644)
    secret.chmod(0o755)
    vals = base_values(port, oport)
    vals["pages"] = [{"path": p} for p in ("/p/a", "/p/b", "/p/c")]
    portal.expire_on = "/p/b"
    pod = Pod(render(vals), secret)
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
    secret = pathlib.Path(tempfile.mkdtemp(prefix="pm-secret-"))
    (secret / "username").write_text(USER)
    (secret / "password").write_text(wrong)
    for p in secret.iterdir():
        p.chmod(0o644)
    secret.chmod(0o755)
    vals = base_values(port, oport)
    vals["pages"] = [{"path": "/p/a"}]
    vals["ready"]["timeoutSeconds"] = 5
    vals["signIn"]["backoffMinutes"] = [0.05, 0.05, 0.05]

    def patch(cfg):  # only the pace: the chart's own guard (at least 60) is a render test
        cfg["intervalSeconds"] = 10

    pod = Pod(render(vals), secret, patch)
    try:
        if not wait_for(lambda: len(pod.events("krateo.page.monitor.round")) >= 7, 420, "seven rounds"):
            return pod
        attempts = [ok for _, ok in portal.logins]
        check("a wrong password is tried a limited number of times (three waits, then one last try)", attempts == [False] * 4, str(attempts))
        sig = [(s["result"], s.get("attempts")) for s in pod.events("krateo.page.monitor.signin")]
        check("the sign-in events: three refusals with a wait, then stopped",
              sig[:4] == [("failed", 1), ("failed", 2), ("failed", 3), ("stopped", 4)], str(sig))
        last = pod.events("krateo.page.monitor.round")[-1]
        check("the round says the sign-in stopped", last["signIn"] == "stopped" and last["ready"] == 0, str(last))
        check("nothing but GETs, and no sign-in after it stopped", portal.violations() == [], str(portal.violations()[:5]))
        n = len(portal.logins)
        (secret / "password").write_text(good)
        if not wait_for(lambda: any(r["ready"] == 1 for r in pod.events("krateo.page.monitor.round")), 120, "a ready round after the Secret changed"):
            return pod
        attempts = [ok for _, ok in portal.logins]
        check("when the Secret changes the next round signs in, once", attempts == [False] * 4 + [True] and len(attempts) == n + 1, str(attempts))
        blobs = pod.blobs()
        blobs["otlp bodies"] = "\n".join(b for _, b in sink.bodies)
        check("neither password is anywhere", leaks([good, wrong], blobs) == [], str(leaks([good, wrong], blobs)))
    finally:
        portal.stop()
        sink.stop()
    return pod


def main():
    pod = {"rounds": scenario_rounds, "expiry": scenario_expiry, "password": scenario_password}[SCENARIO]()
    if fails and pod:
        pod.dump()
    if pod:
        pod.remove()
    print(f"{'FAILED' if fails else 'OK'}: {fails} failed check(s)", flush=True)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
