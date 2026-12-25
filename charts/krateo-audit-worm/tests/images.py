#!/usr/bin/env python3
"""One place that pulls the images this chart's tests run, with a second source for the ones that have it.

Docker Hub refuses some CI runners for minutes (403 on the token, 429, "toomanyrequests"), and retrying on such a runner does not help. An image that is on Docker Hub AND on
mirror.gcr.io under the same manifest digest is then taken from the mirror by that digest and tagged with the name the test uses. The digest is pinned below, next to the tag, and
the pull is BY that digest, so the daemon refuses anything else; a wrong pin is refused (the control below proves it). An image with no pin has no second source: a refusal stops
the run, naming the image and the registry's own words, never in the middle of a test.

  python3 tests/images.py pull IMAGE...        pull each (an image that is already here is left alone)
  python3 tests/images.py selftest             offline: the refusal patterns and "every image the tests use has a pin"
  python3 tests/images.py frommirror IMAGE     take IMAGE from the mirror by its pin, Docker Hub or not (proves the second source works)
  python3 tests/images.py proof IMAGE          on a runner: Docker Hub 'refuses' (IMAGES_TEST_REFUSE), IMAGE must arrive from the mirror under its own name and pinned digest; an unpinned image must stop the run
  python3 tests/images.py control              online: a wrong digest is refused by the mirror (prints SKIP when the mirror cannot be reached; FAIL when GITHUB_ACTIONS is set)

The digests are those of the manifest list, the same on both registries (compared by hand on 2026-12-24 with the registry API: Docker-Content-Digest from registry-1.docker.io and
from mirror.gcr.io). A new tag in a values file needs its line here; `selftest` says which.
"""
import os
import pathlib
import re
import subprocess
import sys
import time
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

MIRROR = "mirror.gcr.io"
PINS = {
    "clickhouse/clickhouse-server:24.8.14.39-alpine": "sha256:b002e56ed5c16e224c312527f6fcba7e77216fec5d7a88a7828f59efc614feb5",
    "clickhouse/clickhouse-server:26.10.3.7-alpine": "sha256:1b09f476eb1109522cfc0e8e4ddf6a4305263e7cdd310f7bd1d3fd29dfcb8b33",
    "clickhouse/clickhouse-server:24.8.14.39": "sha256:1ffa82edee000a42c09313bd9f1293d94c570aee74babc1b3ca9983a35fa597b",
    "clickhouse/clickhouse-server:26.10.3.7": "sha256:739e099abd1157390960a59e4532d21781d8fde57e6e4151cb920ea02c30b1ce",
    "alpine/openssl:3.5.10": "sha256:72ac6c059a033219aa3360ed623af5f77e875f03e8ed652c6a122b40c940e272",
}
# What a registry says when it refuses this client (not when the image or the network is missing): the words from a run on 2026-12-24 were
# "failed to authorize: failed to fetch oauth token: unexpected status from POST request to https://auth.docker.io/token: 403 Forbidden".
REFUSED = re.compile(r"toomanyrequests|too many requests|\b429\b|\b403\b|forbidden|failed to fetch oauth token|failed to authorize|rate limit|data limit exceeded", re.I)


def _run(*args):
    return subprocess.run(list(args), capture_output=True, text=True)


def _present(img):
    return _run("docker", "image", "inspect", img).returncode == 0


def _bare(img):
    """repository:tag without a leading docker.io/ ; None for an image that is not on Docker Hub (a registry host in the first part)."""
    ref = img[len("docker.io/"):] if img.startswith("docker.io/") else img
    first = ref.split("/")[0]
    if "." in first or ":" in first:
        return None
    return ref


def pull_from_mirror(img, digest):
    """The image from the mirror, BY digest, tagged as `img`. Raises when the mirror does not hold exactly that manifest."""
    ref = _bare(img)
    repo = ref.rsplit(":", 1)[0]
    by_digest = f"{MIRROR}/{repo}@{digest}"
    last = ""
    for attempt in range(3):
        r = _run("docker", "pull", "-q", by_digest)
        if r.returncode == 0:
            break
        last = (r.stderr or "") + (r.stdout or "")
        if re.search(r"not found|manifest unknown|no such manifest|does not exist", last, re.I):
            break   # that is an answer, not a hiccup
        time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"could not pull {by_digest}: {last[-300:]}")
    if r.returncode != 0:
        raise RuntimeError(f"the mirror does not hold {by_digest} (refused): {last[-300:]}")
    got = _run("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", by_digest).stdout
    if digest not in got:
        raise RuntimeError(f"the mirror gave another digest than {digest}: {got[:200]}")
    r = _run("docker", "tag", by_digest, img)
    if r.returncode != 0:
        raise RuntimeError(f"could not tag {by_digest} as {img}: {r.stderr[-200:]}")


def pull_image(img, attempts=3, wait=10):
    if _present(img):
        return
    err = ""
    for attempt in range(attempts):
        if os.environ.get("IMAGES_TEST_REFUSE"):   # a test hook: Docker Hub answers this client as it did in CI (see REFUSED), so the whole fallback runs for real
            err = "failed to authorize: failed to fetch oauth token: unexpected status from POST request to https://auth.docker.io/token: 403 Forbidden"
        else:
            r = _run("docker", "pull", "-q", img)
            if r.returncode == 0:
                return
            err = (r.stderr or "") + (r.stdout or "")
        if REFUSED.search(err) and PINS.get(_bare(img) or ""):
            break   # this runner is refused: waiting does not help, the mirror might
        time.sleep(wait * (attempt + 1))
    ref = _bare(img)
    pin = PINS.get(ref or "")
    if not pin or not REFUSED.search(err):
        raise RuntimeError(f"could not pull {img} in {attempts} tries: {err[-400:]}")
    print(f"INFO  {img} refused by its registry ({err.strip().splitlines()[-1][-160:] if err.strip() else ''}); taking it from {MIRROR} by the pinned digest {pin[:19]}...", flush=True)
    pull_from_mirror(img, pin)


def pull_images(images):
    for img in images:
        pull_image(img)


def control():
    """A wrong digest is refused. Online: only the manifest is asked for, no layer is fetched.
    The mirror mostly says "not found". Now and then it answers an unknown digest with something else (seen in CI on 2026-12-24, seconds after it had served the pinned digest):
    no image is a refusal too, provided the mirror still serves the pinned digest. If it doesn't, the second source is gone, and that must be seen on a runner."""
    wrong = "sha256:" + "0" * 64
    img = "clickhouse/clickhouse-server:24.8.14.39-alpine"
    try:
        pull_from_mirror(img, wrong)
    except RuntimeError as e:
        text = str(e)
        if text.startswith("the mirror does not hold"):
            print("PASS  a wrong digest is refused by the mirror")
            return 0
        words = text[-300:]   # the registry's own words are at the END of docker's message
        repo = img.rsplit(":", 1)[0]
        r = _run("docker", "manifest", "inspect", f"{MIRROR}/{repo}@{PINS[img]}")
        if r.returncode == 0:
            print(f"PASS  a wrong digest gives no image, and the mirror still serves the pinned one (its words for the wrong one: {words})")
            return 0
        pinned = ((r.stderr or "") + (r.stdout or ""))[-300:]
        if os.environ.get("GITHUB_ACTIONS"):   # on a runner the mirror is the whole point: the day it stops answering us must be seen
            print(f"FAIL  the mirror does not serve the pinned digest to this runner, so the second source is gone: {pinned}")
            return 1
        print(f"SKIP  the mirror could not be reached, so a refusal is not shown: {pinned}")
        return 0
    print("FAIL  a wrong digest was ACCEPTED")
    return 1


def proof(img, unpinned="busybox:1.36.1-musl"):
    """On a runner: Docker Hub answers as it did in CI (IMAGES_TEST_REFUSE), `img` is not here yet, and the fallback must leave it present under its own name with the pinned digest;
    an image with no pin must still stop the run (and stay absent)."""
    fails = 0

    def check(cond, what):
        nonlocal fails
        print(("PASS  " if cond else "FAIL  ") + what, flush=True)
        fails += 0 if cond else 1
    os.environ["IMAGES_TEST_REFUSE"] = "1"
    pin = PINS[_bare(img)]
    _run("docker", "rmi", "-f", img)
    check(not _present(img), f"{img} is not here before the run")
    try:
        pull_image(img)
        check(_present(img), f"{img} is here under its own name after a refusal from Docker Hub")
        check(pin in _run("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", img).stdout, f"...and it is the pinned manifest {pin[:19]}...")
    except RuntimeError as e:
        check(False, f"the fallback failed: {e}")
    _run("docker", "rmi", "-f", unpinned)
    try:
        pull_image(unpinned, attempts=1, wait=0)
        check(False, f"{unpinned} (no pin) was taken although its registry refused")
    except RuntimeError as e:
        check("could not pull" in str(e) and not _present(unpinned), f"{unpinned} has no second source: the run stops, naming the refusal, and nothing is tagged")
    return 1 if fails else 0


def _control_with(pull, serves):
    """control() on a runner with a made-up docker: `pull` is what a pull by the wrong digest gives (exit, words), `serves` the exit of asking for the pinned digest."""
    import contextlib
    import io
    from unittest import mock

    def fake(*args):
        code, words = pull if args[1] == "pull" else (serves, "") if args[1] == "manifest" else (0, "sha256:" + "0" * 64)
        return subprocess.CompletedProcess(args, code, words, "")
    with mock.patch(f"{__name__}._run", fake), mock.patch("time.sleep"), mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), contextlib.redirect_stdout(io.StringIO()):
        return control()


def selftest():
    fails = 0

    def check(cond, what):
        nonlocal fails
        print(("PASS  " if cond else "FAIL  ") + what)
        fails += 0 if cond else 1
    seen = "failed to authorize: failed to fetch oauth token: unexpected status from POST request to https://auth.docker.io/token: 403 Forbidden"
    check(bool(REFUSED.search(seen)), "the words of the refusal seen in CI are recognised")
    check(bool(REFUSED.search("toomanyrequests: You have reached your unauthenticated pull rate limit")), "a pull rate limit is recognised")
    check(not REFUSED.search("Error response from daemon: manifest unknown") and not REFUSED.search("dial tcp: lookup registry-1.docker.io: no such host"),
          "a missing image and a network failure are NOT taken for a refusal (the mirror is not asked)")
    check(_bare("docker.io/clickhouse/clickhouse-server:1") == "clickhouse/clickhouse-server:1" and _bare("quay.io/openbao/openbao:2.7.3") is None and _bare("cgr.dev/x/y@sha256:1") is None,
          "only Docker Hub names have a mirror name")
    check(all(re.fullmatch(r"sha256:[0-9a-f]{64}", d) for d in PINS.values()), "every pin is a sha256 digest")
    for name, pull, serves, want in (("the mirror says not found", (1, "manifest unknown"), 0, 0), ("another answer, the pinned digest is served", (1, "unexpected status 500"), 0, 0),
                                     ("another answer, the pinned digest is not served", (1, "unexpected status 500"), 1, 1), ("a wrong digest is accepted", (0, ""), 0, 1)):
        got = _control_with(pull, serves)
        check(got == want, f"the control, {name}: exit {want}")
    try:
        import yaml
        root = pathlib.Path(__file__).resolve().parents[3]
        chart = yaml.safe_load((root / "charts/krateo-audit-worm/values.yaml").read_text())
        obs = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())["clickstack"]["clickhouse"]["cluster"]["spec"]["containerTemplate"]["image"]["tag"]
        used = [f"{chart['image']['repository']}:{chart['image']['tag']}", "clickhouse/clickhouse-server:" + obs, "{repository}:{tag}".format(**chart["images"]["openssl"]),
                "clickhouse/clickhouse-server:24.8.14.39-alpine", "clickhouse/clickhouse-server:26.10.3.7-alpine"]
        for u in used:
            check(u in PINS, f"{u} has a pinned second source (add its digest to images.py PINS when a tag changes)")
    except Exception as e:   # no PyYAML or no checkout around the tests: the rest above still holds
        print(f"SKIP  the values were not read: {e}")
    return 1 if fails else 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "pull" and len(sys.argv) > 2:
        try:
            pull_images(sys.argv[2:])
        except RuntimeError as e:
            print(f"FAIL  {e}")
            sys.exit(1)
    elif cmd == "frommirror" and len(sys.argv) == 3:   # the second source itself, end to end, whether or not Docker Hub refuses (a small image is enough)
        try:
            pull_from_mirror(sys.argv[2], PINS[_bare(sys.argv[2])])
            print(f"PASS  {sys.argv[2]} taken from {MIRROR} by its pinned digest")
        except (RuntimeError, KeyError) as e:
            print(f"FAIL  {e}")
            sys.exit(1)
    elif cmd == "proof" and len(sys.argv) == 3:
        sys.exit(proof(sys.argv[2]))
    elif cmd == "selftest":
        sys.exit(selftest())
    elif cmd == "control":
        sys.exit(control())
    else:
        sys.exit(__doc__)
