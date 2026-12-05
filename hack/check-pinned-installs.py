#!/usr/bin/env python3
"""Fail if a workflow or composite action installs kind or a helm plugin from an unpinned download.

helm/kind-action fetched the kind binary and its .sha256sum at run time and failed intermittently
("no properly formatted checksum lines found"); `helm plugin install <url>` does the same through the
plugin's install hook. kind and helm plugins are installed by .github/actions/install-kind and
.github/actions/install-helm-unittest instead: a download with a sha256 pinned in the repository.

Fails on, in .github/workflows and .github/actions:
  1. a `uses:` of anything in FORBIDDEN_USES;
  2. `helm plugin install` (the install hook fetches its own checksum);
  3. `go install ...kind@` (a floating build, nothing verified);
  4. a curl or wget command that names kind and has no sha256 check (`sha256sum` or `shasum -a 256`)
     in the same file within the next CHECK_WINDOW lines.

Run:  python3 hack/check-pinned-installs.py [repo-root] [--self-test]
Exit 0 = clean. --self-test runs the matcher on planted defects; each must be reported, and the
pinned shapes this repo uses must not be.
"""
import pathlib
import re
import sys

FORBIDDEN_USES = ("helm/kind-action", "engineerd/setup-kind", "container-tools/kind-action")
USES = re.compile(r"^\s*-?\s*uses:\s*['\"]?([^\s'\"#]+)")
DOWNLOAD_KIND = re.compile(r"\b(curl|wget)\b.*\bkind\b", re.IGNORECASE)
PLUGIN_INSTALL = re.compile(r"\bhelm\s+plugin\s+install\b")
GO_INSTALL_KIND = re.compile(r"\bgo\s+install\b.*\bkind@")
SHA_CHECK = re.compile(r"\bsha256sum\b|\bshasum\s+(-a\s+)?256\b")
CHECK_WINDOW = 10


def logical_lines(text):
    """(first line number, text) per shell command, backslash continuations joined, comments dropped."""
    out, buf, start = [], "", 0
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if not buf:
            start = n
        if line.rstrip().endswith("\\"):
            buf += line.rstrip()[:-1] + " "
            continue
        out.append((start, buf + line))
        buf = ""
    return out


def problems(name, text):
    found = []
    lines = text.splitlines()
    for n, line in logical_lines(text):
        m = USES.match(line)
        if m and m.group(1).split("@")[0] in FORBIDDEN_USES:
            found.append(f"{name}:{n}: uses {m.group(1)}: install kind with ./.github/actions/install-kind")
        if PLUGIN_INSTALL.search(line):
            found.append(f"{name}:{n}: helm plugin install runs the plugin's own unpinned download; "
                         "use a pinned archive with a sha256 check (see install-helm-unittest)")
        if GO_INSTALL_KIND.search(line):
            found.append(f"{name}:{n}: go install of kind is unpinned and unverified; use ./.github/actions/install-kind")
        if DOWNLOAD_KIND.search(line):
            nearby = "\n".join(lines[n - 1:n - 1 + CHECK_WINDOW])
            if not SHA_CHECK.search(nearby):
                found.append(f"{name}:{n}: kind is downloaded with no sha256 check within {CHECK_WINDOW} lines")
    return found


def scan(root):
    files = sorted(p for d in (".github/workflows", ".github/actions") for p in (root / d).rglob("*")
                   if p.suffix in (".yml", ".yaml"))
    if not files:
        sys.exit(f"no workflow or action files under {root}/.github: wrong root?")
    return [p for f in files for p in problems(str(f.relative_to(root)), f.read_text())]


# Each planted defect must be reported; each clean shape must not.
PLANTED = {
    "kind-action": "      - uses: helm/kind-action@v1\n        with:\n          install_only: true\n",
    "kind-action pinned to a sha": "      - uses: helm/kind-action@0123456789abcdef # v1\n",
    "setup-kind": "    - uses: engineerd/setup-kind@v0.5.0\n",
    "plugin install": "        run: helm plugin install https://github.com/helm-unittest/helm-unittest --version 1.2.1\n",
    "go install": "        run: go install sigs.k8s.io/kind@v0.31.0\n",
    "curl, no check": "        run: |\n          curl -fsSL -o kind https://kind.sigs.k8s.io/dl/v0.31.0/kind-linux-amd64\n          chmod +x kind\n",
    "wget, url on a continuation line": "        run: |\n          wget -q \\\n            https://github.com/kubernetes-sigs/kind/releases/download/v0.31.0/kind-linux-amd64\n",
    "check too far away": "        run: |\n          curl -fsSL -o k https://x/kind-linux-amd64\n" + "          true\n" * 12 + "          sha256sum -c x\n",
}
CLEAN = {
    "pinned curl": "        run: |\n          curl -fsSL -o \"$f\" https://x/kind-linux-amd64\n          echo \"$sha  $f\" | sha256sum -c -\n",
    "the local action": "      - uses: ./.github/actions/install-kind\n",
    "a comment naming the old action": "      # Replaces helm/kind-action; helm plugin install is why\n",
    "curl of something else": "        run: curl -fsSL -o helm.tgz https://get.helm.sh/helm-v3.tar.gz\n",
    "kind: in yaml": "kind: Deployment\n",
}


def self_test():
    bad = []
    for label, text in PLANTED.items():
        if not problems("planted.yaml", text):
            bad.append(f"not reported: {label}")
    for label, text in CLEAN.items():
        if problems("clean.yaml", text):
            bad.append(f"reported but clean: {label}")
    if bad:
        sys.exit("self-test FAILED:\n  " + "\n  ".join(bad))
    print(f"self-test ok: {len(PLANTED)} planted defects reported, {len(CLEAN)} clean shapes passed")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--self-test"]
    if "--self-test" in sys.argv:
        self_test()
    found = scan(pathlib.Path(args[0] if args else "."))
    for p in found:
        print(f"::error::{p}")
    sys.exit(1 if found else 0)
