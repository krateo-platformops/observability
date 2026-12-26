#!/usr/bin/env python3
"""Runs tests/jwks-cases.sh in the chart's own probe image (read from values.yaml, so the test and the chart cannot drift), then runs it
again against mutants of files/jwks-duplicates.sh, files/jwks-targets.jq and files/discover.sh: each mutant must make the cases FAIL, so every
case is shown to see what it claims to. A mutant whose text is not in the file exactly once is VOID and fails the run. A mutant is a list
of (file, old, new) edits, because two layers that guard one thing (a size cap in curl and one after it) must both go.

Needs docker and network access to pull the image. Usage: python3 jwks-docker.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

HERE = os.path.dirname(os.path.abspath(__file__))
CHART = os.path.dirname(HERE)
FILES = os.path.join(CHART, "files")
J = "jwks-duplicates.sh"
Q = "jwks-targets.jq"
D = "discover.sh"


def image(name):
    m = re.search(r"repository:\s*(%s)\s*\n\s*tag:\s*\"([^\"]*@sha256:[0-9a-f]{64})\"" % re.escape(name),
                  open(os.path.join(CHART, "values.yaml")).read())
    if not m:
        sys.exit("FAIL: no digest-pinned %s image in values.yaml" % name)
    return "%s:%s" % (m.group(1), m.group(2))


def run_cases(img, files_dir):
    cmd = ["docker", "run", "--rm", "-v", "%s:/files:ro" % files_dir, "-v", "%s:/cases:ro" % HERE, "-e", "FILES=/files",
           "--entrypoint", "bash", img, "/cases/jwks-cases.sh"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


MUTANTS = [
    ("a redirect is followed", [(J, "--max-redirs 0", "-L --max-redirs 5")]),
    ("no cap on the body (curl's and the check after it)", [(J, "--max-filesize \"${MAX_BYTES}\" ", ""), (J, '[ "${size}" -le "${MAX_BYTES}" ] || { unk "${id}" too_large; return; }', ":")]),
    ("a key of any type is a key", [(J, 'and .kty == "RSA"', "")]),
    ("a body with a byte outside ASCII is read", [(J, "if grep -q -v -E '^[[:print:][:space:]]*$' \"$1\"; then", "if false; then")]),
    ("two Gateways with one hostname are both read", [(J, 'if [ "${name}" != - ] && grep -qxF -- "${name}" "${work}/dup-hosts"; then unk "${id}" same_hostname; continue; fi', ":")]),
    ("one extra name twice is read twice", [(J, 'if grep -qxF -- "${id}" "${work}/dup-ids"; then unk "${id}" same_name; continue; fi', ":")]),
    ("no cap on the platforms", [(J, 'if [ "${n}" -gt "${MAX_PLATFORMS}" ]; then unk "${id}" over_cap; continue; fi', ":")]),
    ("a platform with no authn route is not counted as unknown", [(J, 'if [ "${name}" = - ]; then unk "${id}" no_authn_route; continue; fi', 'if [ "${name}" = - ]; then continue; fi')]),
    ("a status other than 200 is read", [(J, '[ "${code}" = 200 ] || { unk "${id}" status; return; }', ":")]),
    ("one platform with a key is shared with itself or a single holder counts", [(J, "if (c[f] > 1)", "if (c[f] > 0)")]),
    ("the same key twice in one document is shared with itself", [(J, "sort -u \"${work}/fps\"", "cat \"${work}/fps\""), (J, "sort -u \"${work}/fp.tsv\"", "cat \"${work}/fp.tsv\"")]),
    ("a platform read is not counted", [(J, "read_ok=$((read_ok + 1))", ":")]),
    ("no run line when it breaks", [(J, "trap finish EXIT", ":")]),
    ("a failed discovery is ignored", [(J, '[ "$(cat "${WORK_DIR}/discover.status" 2>/dev/null)" = ok ] || exit 1', ":")]),
    ("the Gateway's address is not used (gateway-status)", [(J, 'args+=(--connect-to "::${host}:${port}")', ":")]),
    ("the whole fingerprint is written", [(J, "${fp:0:16}", "${fp}")]),
    ("any Service is an authn", [(Q, "and isauthn(.)))))", "and true))))")]),
    ("only the label makes an authn", [(Q, ' or ($svc.spec.selector["app.kubernetes.io/name"] // "") == $app', "")]),
    ("only the selector makes an authn", [(Q, '($svc.metadata.labels["app.kubernetes.io/name"] // "") == $app or ', "")]),
    ("routes of any gateway of the namespace", [(Q, "and .name == $gname", "and true")]),
    ("a wildcard hostname is asked for", [(Q, "     | select(concrete) ] | sort", "     ] | sort")]),
    ("a plain HTTP listener is a platform", [(Q, 'select(.protocol == "HTTPS" or .protocol == "TLS")', "select(true)")]),
    ("a Service keeps more than its name, labels and selector", [(D, "labels: (.metadata.labels // {})}", "labels: (.metadata.labels // {}), annotations: .metadata.annotations}")]),
    ("a failed Services listing is ignored", [(D, 'svc="$("${KUBECTL}" get services --all-namespaces -o json)" || fail', 'svc="$("${KUBECTL}" get services --all-namespaces -o json)" || :')]),
]


def main():
    img = image("nicolaka/netshoot")
    print("probe image", img)
    code, out = run_cases(img, FILES)
    print(out)
    if code != 0:
        print("FAIL: the cases fail on the real files (exit %d)" % code)
        return 1
    bad = 0
    for label, edits in MUTANTS:
        d = tempfile.mkdtemp()
        try:
            for f in os.listdir(FILES):
                shutil.copy(os.path.join(FILES, f), d)
            for fname, old, new in edits:
                text = open(os.path.join(d, fname)).read()
                if text.count(old) != 1:
                    print("VOID: mutant '%s': its text is not in %s exactly once: %s" % (label, fname, old))
                    return 2
                open(os.path.join(d, fname), "w").write(text.replace(old, new))
            c, o = run_cases(img, d)
            seen = c != 0 and "FAIL" in o
            print("%s  mutant %-62s %s" % ("ok  " if seen else "FAIL", label, "the cases fail" if seen else "NOT SEEN by any case"))
            bad += not seen
        finally:
            shutil.rmtree(d)
    print("%d mutant(s) not seen" % bad if bad else "all cases and mutants behave")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
