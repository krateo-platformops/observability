#!/usr/bin/env python3
"""Resolve every chart and image reference in a repository. Fail if any does not exist.

Four separate outages in this platform were the same defect: a pinned chart or image that
resolved to nothing. Each surfaced 30-45 minutes into a live cluster rebuild, as an opaque
ImagePullBackOff or a composition that reported Ready=True while deploying nothing. Each
would have taken seconds to catch here.

Deliberately regex-driven, not YAML-parsed: most of these files are Helm templates, so they
are not valid YAML, and the references live in printf blocks and doc comments as often as in
values. Matching text finds them all.

values*.yaml files are additionally parsed as YAML: a mapping with a `repository` key (plus
optional `registry`, `tag` or `version`, `digest`) is an image, whatever the lines between its
keys. That is how this repository's charts declare images. A mapping whose tag is a template
expression or absent cannot be resolved: it is skipped and printed with its file and key path.

Exit 1 if any reference is unresolvable. Exit 2 if none is, but some could not be checked because the
registry did not answer (HTTP 429, 5xx, timeout) after the retries: that says nothing about the reference.
"""
import base64, email.utils, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request

import yaml

TIMEOUT = 25
# A registry that answers 429 or 5xx, or does not answer, is retried this many times in all, waiting
# Retry-After (at most MAX_WAIT seconds) or else the BACKOFF steps. Not a fact about the reference.
ATTEMPTS = 4
BACKOFF = (3, 8, 15)
MAX_WAIT = 60

# oci://host/path/chart  — the chart's version is looked for nearby (see pair_version)
OCI = re.compile(r'oci://([a-z0-9.-]+)/([a-zA-Z0-9._/-]+)')
# host/path:tag — an image. Requires a dot in the host so `foo/bar:baz` in prose is skipped.
IMG = re.compile(r'\b([a-z0-9-]+(?:\.[a-z0-9-]+)+)/([a-zA-Z0-9._/-]+):([a-zA-Z0-9._-]+)\b')
VERSION_NEAR = re.compile(r'version:\s*"?([0-9]+\.[0-9]+\.[0-9]+[^"\s]*)"?')

# Anything templated, placeholder, or obviously not a literal.
#   \.\.\.  -- `ghcr.io/.../name:1.2.3` is the usual way docs and comments elide an org.
#             It parses as a perfectly good reference and is never a real one.
SKIP = re.compile(r'\{\{|\$\{|%[sqvd]|CHART_VERSION|VERSION|<[a-zA-Z]|x\.y\.z|\.\.\.|latest$')



# RFC 6761/2606 reserved TLDs + conventional placeholder orgs never resolve and are never
# real deployment refs — they are documentation. Skipping them is not laxity: a check that
# flags `kubernetes.example/hyperkube` in vendored k8s type defs, or `ghcr.io/example/x` in a
# test fixture, cries wolf and gets disabled.
RESERVED_TLDS = (".example", ".invalid", ".test", ".localhost")
PLACEHOLDER_ORGS = ("example", "test", "sample", "your-org", "myorg")

def is_placeholder_ref(host, path):
    if any(host == "example" or host.endswith(t) for t in RESERVED_TLDS):
        return True
    seg = path.split("/", 1)[0] if path else ""
    return seg in PLACEHOLDER_ORGS


class NoAnswer(Exception):
    """The registry (or the path to it) did not ANSWER: HTTP 429, a 5xx, a reset, a timeout, DNS.

    That says nothing about whether the reference exists. 404 and 401 are answers about the
    reference; this is not, and it must never be reported as "unresolvable".
    """

    def __init__(self, code, retry_after=None):
        Exception.__init__(self, "HTTP %s" % code if code else "no HTTP response")
        self.code = code
        self.retry_after = retry_after


def unanswered(code):
    """True for a status that means the registry did not answer (0 = no HTTP response at all)."""
    return code == 0 or code == 429 or code >= 500


def retry_after_seconds(headers):
    """A Retry-After header (seconds, or an HTTP date) as a number of seconds, or None."""
    v = headers.get("Retry-After") if headers is not None else None
    if not v:
        return None
    try:
        return max(0, int(v))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(v)
        return max(0, int(when.timestamp() - time.time()))
    except Exception:
        return None


def open_or_no_answer(req):
    """urlopen that turns "the registry did not answer" into NoAnswer; other HTTP errors pass."""
    try:
        return urllib.request.urlopen(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        if unanswered(e.code):
            raise NoAnswer(e.code, retry_after_seconds(e.headers))
        raise
    except Exception:
        raise NoAnswer(0)


def ghcr_token(repo):
    url = "https://%s/token?scope=repository:%s:pull" % ("ghcr.io", repo)
    try:
        with open_or_no_answer(url) as r:
            return json.load(r).get("token", "")
    except urllib.error.HTTPError:
        return ""


def registry_get(host, repo, ref):
    """registry_get_once, retried while the registry does not ANSWER.

    429, 5xx and "no response" are the registry or the runner's path to it having a bad
    moment, not a fact about the reference: retried up to ATTEMPTS times, waiting what
    Retry-After says (capped at MAX_WAIT) or else BACKOFF. If it stays that way the last
    code is returned and main() reports the reference as NOT CHECKED. 401 and 404 are answers
    about the reference and are never retried, so a missing or private package fails at once.
    """
    last = 0
    for attempt in range(ATTEMPTS):
        try:
            return registry_get_once(host, repo, ref)
        except NoAnswer as e:
            last = e.code
            if attempt == ATTEMPTS - 1:
                break
            wait = e.retry_after if e.retry_after is not None else BACKOFF[min(attempt, len(BACKOFF) - 1)]
            time.sleep(min(wait, MAX_WAIT))
    return last


def registry_get_once(host, repo, ref):
    """HEAD-ish GET of a manifest, ANONYMOUSLY. Returns HTTP status; raises NoAnswer.

    401 counts as a failure and that is deliberate: the child's kubelet and core-provider
    pull without credentials, so "exists but needs auth" is indistinguishable from "gone"
    at the point where it matters. A private package fails provisioning exactly like a
    missing one.
    """
    # `tag@sha256:...` pins by digest: the registry resolves the digest, so ask for that.
    tag_only = ref.split("@", 1)[0]
    if "@" in ref:
        ref = ref.split("@", 1)[1]
    if host == "ghcr.io":
        tok = ghcr_token(repo)
        auth = {"Authorization": "Bearer " + tok} if tok else {}
        base = "https://ghcr.io/v2"
    elif host in ("docker.io", "registry-1.docker.io", "docker.hyperdx.io"):
        # docker.hyperdx.io is a vanity name for Docker Hub: its /v2/ answers 307 to
        # registry-1.docker.io and its 401 challenge points at auth.docker.io. Without this
        # branch it is queried without a token and every hyperdx image reads as unresolvable.
        # Docker Hub official images ("rabbitmq", "nginx") live under library/. Querying
        # the bare name returns 401, which would flag every official image as broken —
        # the exact cry-wolf failure that gets a check disabled.
        if "/" not in repo:
            repo = "library/" + repo
        u = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:%s:pull" % repo
        try:
            with open_or_no_answer(u) as r:
                tok = json.load(r)["token"]
        except urllib.error.HTTPError:
            tok = ""
        auth = {"Authorization": "Bearer " + tok} if tok else {}
        base = "https://registry-1.docker.io/v2"
    elif host == "quay.io":
        # quay's /v2 manifest endpoint returns 401 for an ABSENT tag as often as 404, which is
        # indistinguishable from "needs auth". Its tag API is authoritative and anonymous, so
        # ask it directly: a tag either is in the active-tag list or it is not.
        try:
            u = "https://quay.io/api/v1/repository/%s/tag/?specificTag=%s&onlyActiveTags=true" % (repo, tag_only or ref)
            with open_or_no_answer(u) as r:
                return 200 if json.load(r).get("tags") else 404
        except urllib.error.HTTPError as e:
            return e.code
    else:  # other anonymous-friendly registries
        auth = {}
        base = "https://%s/v2" % host

    hdrs = dict(auth)
    hdrs["Accept"] = ",".join([
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    ])
    url = "%s/%s/manifests/%s" % (base, repo, ref)
    try:
        with open_or_no_answer(urllib.request.Request(url, headers=hdrs)) as r:
            return r.status
    except urllib.error.HTTPError as e:
        # A registry that answers 401 with the standard Bearer challenge (public.ecr.aws, a vanity name in front of
        # another registry) hands out anonymous pull tokens. Follow the challenge ONCE, anonymously: no credentials
        # are ever sent, so a private image still fails and a missing tag still answers 404 -- but a public image
        # on such a registry stops reading as unresolvable.
        tok = anonymous_token(e.headers.get("WWW-Authenticate", "")) if e.code == 401 and not auth else ""
        if not tok:
            return e.code
        hdrs["Authorization"] = "Bearer " + tok
        try:
            with open_or_no_answer(urllib.request.Request(url, headers=hdrs)) as r:
                return r.status
        except urllib.error.HTTPError as e2:
            return e2.code


CHALLENGE = re.compile(r'(\w+)="([^"]*)"')


def anonymous_token(www_authenticate):
    """An anonymous pull token from a registry's Bearer challenge, or "" if there is none. https realm only."""
    if not www_authenticate.lower().startswith("bearer "):
        return ""
    p = dict(CHALLENGE.findall(www_authenticate))
    realm = p.get("realm", "")
    if not realm.startswith("https://"):
        return ""
    q = urllib.parse.urlencode({k: p[k] for k in ("service", "scope") if k in p})
    try:
        with open_or_no_answer(realm + ("?" + q if q else "")) as r:
            d = json.load(r)
            return d.get("token") or d.get("access_token") or ""
    except urllib.error.HTTPError:
        return ""


NAME_NEAR = re.compile(r'^\s*(?:-\s+)?(?:chart|name):\s*"?([a-z0-9][a-z0-9._-]*)"?\s*$')


def pair_name(lines, idx):
    """Find the chart NAME declared near an oci:// line.

    Several repos pin `repo: oci://host/org/charts` with the chart name in a separate
    `chart:` or `name:` key. Querying the repo root instead of the chart is meaningless —
    it fails for every pin, correct or not, which would make this check pure noise.
    """
    for off in (0, 1, 2, -1, -2, 3, -3):
        j = idx + off
        if 0 <= j < len(lines):
            m = NAME_NEAR.match(lines[j])
            if m:
                return m.group(1)
    return None


def pair_version(lines, idx):
    """Find the chart version declared near an oci:// line.

    Charts are pinned in several shapes across these repos — {url, version},
    {repo, chart, version}, and printf blocks where the two are lines apart — so look in a
    small window both ways rather than assuming one layout.
    """
    for off in (0, 1, 2, -1, -2, 3, -3):
        j = idx + off
        if 0 <= j < len(lines):
            m = VERSION_NEAR.search(lines[j])
            if m and not SKIP.search(m.group(1)):
                return m.group(1)
    return None


REPO_LINE = re.compile(r'^\s*repository:\s*["\']?([a-zA-Z0-9][a-zA-Z0-9._/-]*)["\']?\s*(?:#.*)?$')
TAG_LINE = re.compile(r'^\s*tag:\s*["\']?([a-zA-Z0-9][a-zA-Z0-9._-]*)["\']?\s*(?:#.*)?$')
REG_LINE = re.compile(r'^\s*registry:\s*["\']?([a-zA-Z0-9._-]*)["\']?\s*(?:#.*)?$')


def split_image(lines, idx):
    """Pair a `repository:` line with its neighbouring `tag:` (and optional `registry:`).

    This is the DOMINANT way Helm charts declare images:

        image:
          repository: ghcr.io/org/name
          tag: "1.2.3"

    The single-line matcher never sees these, which is not a corner case — it is most
    charts. It cost a real miss: nutanix-v4-proxy referenced
    ghcr.io/krateo-blueprints/nutanix-v4-proxy, an image that does not exist, and the
    check reported "all references resolve" because it found nothing to check.
    """
    m = REPO_LINE.match(lines[idx])
    if not m:
        return None
    repo = m.group(1)
    if repo.startswith("oci://") or SKIP.search(lines[idx]):
        return None            # chart dependency, handled by the OCI matcher
    tag = registry = None
    for off in (1, 2, 3, -1, -2, -3, 4, -4):
        j = idx + off
        if not (0 <= j < len(lines)):
            continue
        if tag is None:
            t = TAG_LINE.match(lines[j])
            if t and not SKIP.search(t.group(1)):
                tag = t.group(1)
        if registry is None:
            r = REG_LINE.match(lines[j])
            if r is not None:
                registry = r.group(1)
    if not tag:
        return None                     # no resolvable tag -> cannot check, skip
    if registry:
        host, path = registry, repo
    elif "/" in repo and "." in repo.split("/")[0]:
        host, path = repo.split("/", 1)  # repository already carries the host
    else:
        host, path = "docker.io", repo   # bare name -> Docker Hub (library/ added later)
    return host, path, tag


def _scalar(node):
    return node.value if isinstance(node, yaml.ScalarNode) else None


def yaml_images(text):
    """Images declared as YAML mappings with `repository` (+ registry, tag/version, digest).

    Returns (refs, unchecked): refs are (host, path, tag, line); unchecked are
    (key path, line, reason) for mappings that name a repository but cannot be resolved
    (templated or absent tag). A `repository` that is an oci:// URL is a chart dependency,
    not an image, and is left to the OCI matcher.
    """
    refs, unchecked = [], []

    def walk(node, trail):
        if isinstance(node, yaml.MappingNode):
            keys = {_scalar(k): (k, v) for k, v in node.value if _scalar(k) is not None}
            if "repository" in keys:
                repo_node = keys["repository"][1]
                repo = _scalar(repo_node)
                where = ".".join(trail) or "<root>"
                line = repo_node.start_mark.line + 1
                if repo and "://" not in repo:
                    registry = _scalar(keys["registry"][1]) if "registry" in keys else None
                    tag = _scalar(keys["tag"][1]) if "tag" in keys else None
                    if not tag and "version" in keys:
                        tag = _scalar(keys["version"][1])
                    digest = _scalar(keys["digest"][1]) if "digest" in keys else None
                    if tag and digest and "@" not in tag:
                        tag = tag + "@" + digest
                    elif not tag and digest:
                        tag = digest
                    if any(SKIP.search(t) for t in (repo, registry or "")) or not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]*$", repo):
                        unchecked.append((where, line, "templated or non-literal repository"))
                    elif not tag:
                        unchecked.append((where, line, "no tag (the chart's default applies)"))
                    elif SKIP.search(tag):
                        unchecked.append((where, line, "templated tag %r" % tag))
                    else:
                        if registry:
                            host, path = registry, repo
                        elif "/" in repo and "." in repo.split("/")[0]:
                            host, path = repo.split("/", 1)
                        else:
                            host, path = "docker.io", repo
                        refs.append((host, path, tag, line))
            for k, v in node.value:
                walk(v, trail + [_scalar(k) or "?"])
        elif isinstance(node, yaml.SequenceNode):
            for i, v in enumerate(node.value):
                walk(v, trail + [str(i)])

    for doc in yaml.compose_all(text):
        if doc is not None:
            walk(doc, [])
    return refs, unchecked


# The denominator. A run that examines almost nothing must not print "all references
# resolve": this script once did exactly that, pruning charts/ and seeing 3 chart refs and 0
# image refs while the real image pins live in charts/*/values.yaml.
# Measured 2026-11-28 (python3 hack/preflight-refs.py --list .): 4 chart refs, 4 image refs
# counting `host/path:tag` strings and neighbouring-line `repository:`/`tag:` pairs; 4 chart refs
# and 6 image refs once values.yaml mappings are parsed as YAML (it adds the digest-pinned
# krateo-slo-rollup image and otel-collector-deployment's, whose tag sits under a comment block).
# Floor = measured minus ~20%, rounded down. Raise it when the count grows; lower it only
# with a reason.
MIN_CHARTS = 3
MIN_IMAGES = 4

# Directories the scan skips, each with the reason. Everything else is scanned, charts/ included.
#   .git, node_modules      not ours: VCS metadata and installed JS dependencies.
#   charts/<name>/charts/   vendored subcharts (committed, hack/vendored-subcharts.json): upstream's refs, which
#                           we do not pin and which are not ours to fix. Detected by path shape,
#                           not by the name "charts", so charts/ itself is scanned.
#   testdata/, test/, tests/  fixtures: refs there are deliberately fake or illustrative.
#                           Checked 2026-11-28: skipping them changes no count.
# (ops/ and docs/design/ were skipped before; no justification survives -- docs/design/ does
# not exist, and the refs under ops/ are deployable harness refs. Scanning them changed no
# count on 2026-11-28, so they are no longer skipped.) Packaged *.tgz are never read: only
# .yaml/.yml/.tpl/.json files are opened.
PRUNE_NAMES = (".git", "node_modules")
FIXTURE_SEGS = ("testdata/", "test/", "tests/")


def is_vendored_chart_dir(root, dirpath, name):
    """True for charts/<chart>/charts, the helm dependency directory."""
    rel = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/").split("/")
    return len(rel) >= 3 and rel[-1] == "charts" and rel[-3] == "charts"


def is_fixture_dir(rel_dir):
    return any(("/" + rel_dir).find("/" + seg) != -1 for seg in FIXTURE_SEGS)


def scan(root, skipped=None, unchecked=None):
    charts, images = set(), set()
    skipped = skipped if skipped is not None else set()
    unchecked = unchecked if unchecked is not None else []
    for dirpath, dirnames, filenames in os.walk(root):
        keep = []
        for d in dirnames:
            full = os.path.relpath(os.path.join(dirpath, d), root).replace(os.sep, "/")
            if d in PRUNE_NAMES or is_vendored_chart_dir(root, dirpath, d):
                skipped.add(full + "/")
            else:
                keep.append(d)
        dirnames[:] = keep
        for fn in filenames:
            if not fn.endswith((".yaml", ".yml", ".tpl", ".json")):
                continue
            rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/") + "/"
            if is_fixture_dir(rel_dir):
                skipped.add(rel_dir)
                continue
            p = os.path.join(dirpath, fn)
            try:
                lines = open(p, encoding="utf-8", errors="replace").read().split("\n")
            except Exception:
                continue
            rel = os.path.relpath(p, root)
            yaml_done = False
            if fn.startswith("values") and fn.endswith((".yaml", ".yml")):
                try:
                    refs, skips = yaml_images("\n".join(lines))
                    yaml_done = True
                    for host, path, tag, ln in refs:
                        if not is_placeholder_ref(host, path):
                            images.add((host, path, tag, rel, ln))
                    for where, ln, why in skips:
                        unchecked.append((rel, where, ln, why))
                except yaml.YAMLError as e:
                    unchecked.append((rel, "<file>", 0, "not parseable as YAML (%s); line matcher used" % str(e).splitlines()[0]))
            for i, line in enumerate(lines):
                for m in OCI.finditer(line):
                    host, path = m.group(1), m.group(2).rstrip('"\'/,')
                    if SKIP.search(m.group(0)):
                        continue
                    ver = pair_version(lines, i)
                    # `oci://host/org/charts` is a repo root, not a chart. Append the
                    # chart name from a neighbouring key when the path clearly lacks one.
                    if path.rsplit("/", 1)[-1] in ("charts", "chart"):
                        nm = pair_name(lines, i)
                        if nm:
                            path = path + "/" + nm
                        else:
                            continue  # repo root with no resolvable chart name — not a ref
                    elif "/" not in path:
                        # `repository: oci://ghcr.io/clickhouse` in a Chart.yaml dependency: the
                        # path is an org, the chart is the neighbouring `name:`. Querying the org
                        # as if it were a chart is a false 401 (seen 2026-11-28).
                        nm = pair_name(lines, i)
                        if not nm:
                            continue
                        path = path + "/" + nm
                    if ver and not is_placeholder_ref(host, path):
                        charts.add((host, path, ver, rel, i + 1))
                sp = None if yaml_done else split_image(lines, i)
                if sp and not is_placeholder_ref(sp[0], sp[1]):
                    images.add((sp[0], sp[1], sp[2], rel, i + 1))
                for m in IMG.finditer(line):
                    host, path, tag = m.group(1), m.group(2), m.group(3)
                    if SKIP.search(m.group(0)) or host.endswith((".krateo.dev", ".svc")):
                        continue
                    # A web link, not an image. `https://wiki.xen.org/wiki/Bus:Device.Function`
                    # in an OpenAPI description matches host/path:tag exactly, and these repos
                    # vendor tens of thousands of lines of upstream specs full of such links.
                    # No image reference is ever written with a scheme, so this discriminates
                    # precisely -- unlike skipping prose keys, which would also have to guess
                    # at block scalars and would start losing real references.
                    if line[:m.start()].rstrip().endswith("//"):
                        continue
                    if "/" not in path and host.count(".") < 1:
                        continue
                    if is_placeholder_ref(host, path):
                        continue
                    images.add((host, path, tag, rel, i + 1))
    return charts, images


def floor_errors(charts, images):
    errs = []
    if len(charts) < MIN_CHARTS:
        errs.append("examined %d chart refs, expected at least %d" % (len(charts), MIN_CHARTS))
    if len(images) < MIN_IMAGES:
        errs.append("examined %d image refs, expected at least %d" % (len(images), MIN_IMAGES))
    return errs


def check_all(charts, images, get=None):
    """Resolve every reference; returns (bad, unchecked), each a list of (kind, ref, rel, ln, code)."""
    get = get or registry_get
    bad, unchecked = [], []
    for kind, label, refs in (("chart", "chart references", charts), ("image", "image references", images)):
        print("%s (%d)" % (label, len(refs)))
        for host, path, ver, rel, ln in sorted(refs):
            code = get(host, path, ver)
            name = "%s/%s:%s" % (host, path, ver)
            if code == 200:
                status = "OK"
            elif unanswered(code):
                status = "SKIP"
                unchecked.append((kind, name, rel, ln, code))
            else:
                status = "FAIL"
                bad.append((kind, name, rel, ln, code))
            print("  %-4s %s   (%s:%d)" % (status, name, rel, ln))
        print()
    return bad, unchecked


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    list_only = "--list" in sys.argv[1:]   # no network; used by tests/preflight-refs.py only
    root = args[0] if args else "."
    skipped, unchecked = set(), []
    charts, images = scan(root, skipped, unchecked)
    print("skipped directories (%d): %s" % (len(skipped), ", ".join(sorted(skipped)) or "none"))
    print("image mappings not checked (%d):" % len(unchecked))
    for rel, where, ln, why in sorted(unchecked):
        print("  %s:%d  %s  -- %s" % (rel, ln, where, why))
    errs = floor_errors(charts, images)
    if errs:
        for e in errs:
            print("FAIL: " + e)
        print("The scan examined too little to say anything: a green result here would mean nothing.")
        return 1
    if list_only:
        print("chart references (%d)" % len(charts))
        for host, path, ver, rel, ln in sorted(charts):
            print("  %s/%s:%s   (%s:%d)" % (host, path, ver, rel, ln))
        print("image references (%d)" % len(images))
        for host, path, tag, rel, ln in sorted(images):
            print("  %s/%s:%s   (%s:%d)" % (host, path, tag, rel, ln))
        return 0
    bad, no_answer = check_all(charts, images)
    if bad:
        print("UNRESOLVABLE REFERENCES: %d" % len(bad))
        for kind, ref, rel, ln, code in bad:
            print("  %-6s %s  -> HTTP %s   %s:%d" % (kind, ref, code, rel, ln))
        print()
        print("A reference that does not resolve here fails at provisioning time instead,")
        print("as an ImagePullBackOff or a composition that reports Ready=True and deploys nothing.")
    if no_answer:
        print("REGISTRY REFUSED TO ANSWER, REFERENCE NOT CHECKED: %d" % len(no_answer))
        for kind, ref, rel, ln, code in no_answer:
            print("  %-6s %s  -> %s after %d attempts   %s:%d" % (
                kind, ref, "HTTP %s" % code if code else "no HTTP response", ATTEMPTS, rel, ln))
        print()
        print("This is not a finding about the reference: the registry answered 429, a 5xx or nothing")
        print("every time. Nothing was verified for these; run the check again later.")
    if bad:
        return 1
    if no_answer:
        return 2
    print("all references resolve")
    return 0


if __name__ == "__main__":
    sys.exit(main())
