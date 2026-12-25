#!/usr/bin/env python3
"""Runs tests/probe-cases.sh in the chart's own image (read from Chart.yaml, so the test and the chart cannot drift), then
runs it again against mutants of files/probe.sh and files/targets.jq: each mutant must make the cases FAIL, so every case is
shown to see what it claims to. A mutant whose text is not in the file exactly once is VOID and fails the run.

Needs docker and network access to pull the image. Usage: python3 probe-docker.py
"""
import datetime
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


def image(name):
    """The image a chart runs, from values.yaml: the repository and its tag with the digest (Chart.yaml's annotation has no digest)."""
    m = re.search(r"repository:\s*(%s)\s*\n\s*tag:\s*\"([^\"]*@sha256:[0-9a-f]{64})\"" % re.escape(name),
                  open(os.path.join(CHART, "values.yaml")).read())
    if not m:
        sys.exit("FAIL: no digest-pinned %s image in values.yaml" % name)
    return "%s:%s" % (m.group(1), m.group(2))


def fmt(t):
    return t.strftime("%Y%m%d%H%M%SZ")


def run_cases(img, files_dir):
    now = datetime.datetime.now(datetime.timezone.utc)
    env = {
        "START": fmt(now - datetime.timedelta(days=1)),
        "OLD_START": fmt(now - datetime.timedelta(days=10)),
        "END5": fmt(now + datetime.timedelta(days=5, hours=1)),
        "END30": fmt(now + datetime.timedelta(days=30, hours=1)),
        "END400": fmt(now + datetime.timedelta(days=400, hours=1)),
        "EXPIRED_END": fmt(now - datetime.timedelta(days=1) + datetime.timedelta(hours=1)),
    }
    cmd = ["docker", "run", "--rm", "-v", "%s:/files:ro" % files_dir, "-v", "%s:/cases:ro" % HERE, "-e", "FILES=/files"]
    for k, v in env.items():
        cmd += ["-e", "%s=%s" % (k, v)]
    cmd += ["--entrypoint", "bash", img, "/cases/probe-cases.sh"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


MUTANTS = [
    ("discover.sh", "a failed listing fails the init container", 'fail() { echo failed >"${WORK_DIR}/discover.status"; exit 0; }', 'fail() { echo failed >"${WORK_DIR}/discover.status"; exit 1; }'),
    ("discover.sh", "a missing Gateway API is an error", 'echo \'{"items":[]}\' >"${WORK_DIR}/${kind}.json"', 'fail'),
    ("discover.sh", "discovery asks every API group again (the RED case)", 'groups="$("${KUBECTL}" get --raw /apis)" || fail', '"${KUBECTL}" api-resources >/dev/null || fail\ngroups="$("${KUBECTL}" get --raw /apis)" || fail'),
    ("discover.sh", "a group read that fails is ignored", 'groups="$("${KUBECTL}" get --raw /apis)" || fail', 'groups="$("${KUBECTL}" get --raw /apis)" || :'),
    ("discover.sh", "the kinds read that fails is ignored", 'served="$("${KUBECTL}" get --raw "/apis/gateway.networking.k8s.io/${version}")" || fail', 'served="$("${KUBECTL}" get --raw "/apis/gateway.networking.k8s.io/${version}")" || :'),
    ("probe.sh", "a failed discovery is ignored", '[ "$(cat "${WORK_DIR}/discover.status" 2>/dev/null)" = ok ] || exit 1', ":"),
    ("probe.sh", "chain judged with the clock", ' -no_check_time "${ca[@]}"', ' "${ca[@]}"'),
    ("probe.sh", "days rounded up", "days_left: (($end - $now) / 86400 | floor), name_match", "days_left: (($end - $now) / 86400 | ceil), name_match"),
    ("probe.sh", "name match always true", "if printf '%s\\n' \"${leaf}\" | openssl x509 -noout -checkhost \"${name}\" 2>/dev/null | grep -q 'does match certificate'; then", "if true; then"),
    ("probe.sh", "no run line when it breaks", "trap finish EXIT", ":"),
    ("probe.sh", "failures not counted", "failed=$((failed + 1))", ":"),
    ("probe.sh", "no timeout on the handshake", 'timeout "$((CONNECT_TIMEOUT * 2))" openssl', "openssl"),
    ("probe.sh", "cap ignored", '[ "${n}" -gt "${MAX_ADDRESSES}" ]', "false"),
    ("probe.sh", "nameless certificate probed", 'if [ -z "${name}" ]; then skipped=$((skipped + 1)); continue; fi', ":"),
    ("probe.sh", "the intermediates are read only when a list is set (listeners keep the leaf alone)", '  for f in "${cdir}"/c*.pem; do\n    [ "${f}" = "${cdir}/c1.pem" ] && continue', '  for f in $([ -n "${AUTHORITIES:-}${SERVER_ADDRESSES:-}" ] && echo "${cdir}"/c*.pem); do\n    [ "${f}" = "${cdir}/c1.pem" ] && continue'),
    ("probe.sh", "an intermediate that ends first is ignored", "if $interend != null and $interend < $leafend then $interend else $leafend end", "$leafend"),
    ("probe.sh", "used is true for any CA file", "      used=false\n", "      used=true\n"),
    ("probe.sh", "the chain the server sent is not given to the check of used", "un=(); [ -s \"${dd}chain.pem\" ] && un=(-untrusted \"${dd}chain.pem\")", "un=()"),
    ("probe.sh", "an intermediate cannot be the anchor", " -partial_chain", ""),
    ("probe.sh", "unknown counts as false", 'if [ "${okservers}" -gt 0 ]; then', "if true; then"),
    ("probe.sh", "a missing ConfigMap is silence", 'if [ ! -e "${path}" ]; then authority_fail missing; return; fi', 'if [ ! -e "${path}" ]; then return; fi'),
    ("probe.sh", "an empty file is silence", 'if [ ! -s "${path}" ]; then authority_fail empty; return; fi', 'if [ ! -s "${path}" ]; then return; fi'),
    ("probe.sh", "a file with no certificate is silence", 'if [ "${n}" -eq 0 ]; then authority_fail unreadable; fi', ":"),
    ("probe.sh", "servers judged against the system roots", 'PROBE_CA="${bundle}" PROBE_KIND=server probe', 'PROBE_KIND=server probe'),
    ("probe.sh", "server lines without kind", "(if $kind != \"\" then {kind:$kind} else {} end)\n        + {days_left", "{days_left"),
    ("probe.sh", "the run line always has authorities", '(if $withauth == "yes" then', '(if true then'),
    ("probe.sh", "only the first certificate of a file is read", "for f in \"${d}\"/a*.pem; do\n    [ -e \"${f}\" ] || break", "for f in \"${d}\"/a1.pem; do\n    [ -e \"${f}\" ] || break"),
    ("targets.jq", "no wildcard route filter", "select(concrete)\n              | select(hostmatch($l.hostname; .))", "select(hostmatch($l.hostname; .))"),
    ("targets.jq", "listeners not grouped by certificate", "([.tls.certificateRefs[]? | \"\\(.namespace // $gns)/\\(.name)\"] | sort),", "(.name),"),
    ("targets.jq", "routes of any gateway", "and .name == $gname", "and true"),
]


def main():
    img = image("nicolaka/netshoot")
    kimg = image("alpine/k8s")
    print("probe image", img, "\ndiscover image", kimg)
    # The discover container runs the real kubectl in the cluster only; here its image must at least have what discover.sh uses.
    p = subprocess.run(["docker", "run", "--rm", "--entrypoint", "sh", kimg, "-c",
                        "kubectl version --client >/dev/null && command -v grep >/dev/null && command -v sh >/dev/null"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        print("FAIL: the discover image lacks kubectl, sh or grep:", p.stdout + p.stderr)
        return 1
    code, out = run_cases(img, FILES)
    print(out)
    if code != 0:
        print("FAIL: the cases fail on the real files (exit %d)" % code)
        return 1
    bad = 0
    for fname, label, old, new in MUTANTS:
        d = tempfile.mkdtemp()
        try:
            for f in os.listdir(FILES):
                shutil.copy(os.path.join(FILES, f), d)
            text = open(os.path.join(d, fname)).read()
            if text.count(old) != 1:
                print("VOID: mutant '%s': its text is not in %s exactly once" % (label, fname))
                return 2
            open(os.path.join(d, fname), "w").write(text.replace(old, new))
            c, o = run_cases(img, d)
            seen = c != 0 and "FAIL" in o
            print("%s  mutant %-45s %s" % ("ok  " if seen else "FAIL", label, "the cases fail" if seen else "NOT SEEN by any case"))
            bad += not seen
        finally:
            shutil.rmtree(d)
    print("%d mutant(s) not seen" % bad if bad else "all cases and mutants behave")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
