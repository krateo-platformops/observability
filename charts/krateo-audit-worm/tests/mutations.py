#!/usr/bin/env python3
"""Breaks the properties of krateo-audit-worm's signed head that matter most, one at a time, in a COPY of the chart's scripts, and runs
tests/checkpoints-docker.py against each copy. A property is covered when its own check goes red under its mutation: a test that stays green with the
property broken tests nothing. With no argument it also runs the unmutated copy (`control`) first, which must be green (a control for the harness itself).

Run: python3 charts/krateo-audit-worm/tests/mutations.py [control | NAME ...]     Needs docker, helm, PyYAML. One full docker suite per name (minutes each);
through ~/krateo/heavy.sh when the machine is shared. Exit 0 = every mutation was caught by the check it names.
"""
import pathlib
import shutil
import subprocess
import sys
import tempfile

CHART = pathlib.Path(__file__).resolve().parent.parent

# name: (what is broken, [(old, new)] in templates/configmap-scripts.yaml, a substring of the check that must go red)
MUTATIONS = {
    "owed-from-sealed-at": (
        "the head is behind by sealed_at, not window_end",
        [("seal_seq > $H_SEQ AND window_end < $RUN_T - toIntervalSecond($((LAGS + G)))\")\n", "seal_seq > $H_SEQ AND sealed_at < $RUN_T - toIntervalSecond($((LAGS + G)))\")\n")],
        "stale_head (High)"),
    "unchecked-signature-written": (
        "a signature that fails the pinned-key check is written anyway",
        [("echo \"check: $BAD\"; : > \"$W/stop\"; set_status check fail signature_invalid \"$BAD\"", "echo \"check: $BAD\"; : > \"$W/ok\"")],
        "a wrong pin, run 1"),
    "no-check-and-set": (
        "the head is written without the version it was read at",
        [("printf '{\"options\":{\"cas\":%s},\"data\":", "printf '{\"options\":{\"unchecked\":\"%.0s\"},\"data\":")],
        "loses the check-and-set"),
    "head-detached-ignored": (
        "the seal at the head's number may have another hash",
        [("if [ \"$DB_HASH\" != \"$H_HASH\" ]; then head_event head_detached", "if [ \"x\" != \"x\" ]; then head_event head_detached")],
        "the seal pod says head_detached"),
    "incremental-skips-rows": (
        "a head after a head is signed without rehashing the rows added since the previous head",
        [("+ (SELECT countIf(row_hash != {{ include \"krateo-audit-worm.rowHash\" . }}) FROM {{ .Values.wormTable }} WHERE ingested_at > toDateTime64('$_be', 9)", "+ (SELECT 0"),   # a seal table without the four more columns
         ("SELECT countIf(row_hash != {{ include \"krateo-audit-worm.rowHash\" . }}) FROM {{ .Values.wormTable }} WHERE ingested_at > toDateTime64('$_be', 9)", "SELECT 0")],
        "a row of the NEW window that does not hash is not endorsed"),
    "deleted-head-is-empty": (
        "a head whose data is gone is read as no record at all (a new anchor)",
        [("    missing)\n      head_event head_missing \"the signed head's data is gone from the key service (a deleted or destroyed version): nothing is signed or anchored\"\n      return 0 ;;\n",
          "    missing)\n      KIND=anchor; PSEQ=0; PDIG=$ZEROS ;;\n")],
        "a soft-deleted head (bao kv delete): the seal pod says head_missing"),
    "junk-copies-trusted": (
        "the verifier accepts a copy whose signature does not verify",
        [("openssl dgst -sha256 -verify \"$_pem\" -signature \"$W/s.der\" \"$4\" >/dev/null 2>&1 || { echo invalid; return; }", "openssl dgst -sha256 -verify \"$_pem\" -signature \"$W/s.der\" \"$4\" >/dev/null 2>&1 || true")],
        "junk and forged copies change no status"),
    "signer-ignores-copies-above": (
        "the seal pod signs although a verified copy is above the record",
        [("printf '%s\\n' \"$ASEQ\" > \"$W/above.ok\"", ":")],
        "signer: the record is one head back"),
    "signer-believes-every-row": (
        "a stored copy blocks the signer without its signature being checked",
        [("if [ \"$(check_one \"$AKID\" \"$ASNS\" \"$ASIG\" \"$W/a.msg\")\" = \"ok\" ]; then", "if true; then")],
        "signer: 100 false copies above the head"),
    "signer-no-second-read": (
        "a copy above the head that was read is a regression, without reading the head again",
        [("elif [ \"$NSEQ\" -ge \"$ASEQ\" ]; then", "elif false; then")],
        "the head has caught up since: head_race"),
    "signer-keeps-the-signature": (
        "a signature that is not written stays on the volume",
        [("trap 'rm -f \"$W/out/sig\" \"$W/head.json\"' EXIT", ":")],
        "the signature that was not written is nowhere"),
    "walk-ignores-same-seal": (
        "two different messages for one seal (and two heads that name one predecessor) are not a violation",
        [("if ((pd[d] in fk) && fk[pd[d]] != d) { viol[d] = 1; viol[fk[pd[d]]] = 1 } else fk[pd[d]] = d", "fk[pd[d]] = d"),
         ("if (i > 1 && sq[d] == sq[L[i - 1]]) { viol[d] = 1; viol[L[i - 1]] = 1 }", "if (0) { viol[d] = 1 }")],
        "the same newest seal signed again"),
    "walk-ignores-jumps": (
        "a head numbered between another head's number and the one it names is not a violation",
        [("if (sq[L[j]] < sq[d]) { viol[d] = 1; viol[L[j]] = 1 }", "if (0) { viol[d] = 1 }")],
        "copy of B missing, rolled back to A"),
}


def indent4(t):
    return "\n".join(("    " + l if l else l) for l in t.split("\n"))


def run(copy_chart):
    r = subprocess.run([sys.executable, str(copy_chart / "tests" / "checkpoints-docker.py")], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


names = sys.argv[1:] or ["control", *MUTATIONS]
bad = 0
with tempfile.TemporaryDirectory() as tmp:
    shutil.copytree(CHART.parents[1] / "tests", pathlib.Path(tmp) / "tests")   # the suite imports docker_guard from the repository's tests, three levels above its own directory
    for name in names:
        dst = pathlib.Path(tmp) / name / "krateo-audit-worm"
        shutil.copytree(CHART, dst)
        if name != "control":
            what, edits, want = MUTATIONS[name]
            f = dst / "templates" / "configmap-scripts.yaml"
            s = f.read_text()
            for old, new in edits:
                if s.count(old) != 1 and s.count(indent4(old)) != 1:
                    print(f"FAIL  {name}: the text to break occurs {s.count(old)} times, the mutation is stale")
                    bad += 1
                    break
                s = s.replace(old, new) if s.count(old) == 1 else s.replace(indent4(old), indent4(new))
            else:
                f.write_text(s)
            if bad and s == f.read_text() and False:
                continue
        rc, out = run(dst)
        red = [l for l in out.splitlines() if l.startswith("FAIL")]
        if name == "control":
            ok = rc == 0
            print(f"{'PASS' if ok else 'FAIL'}  control (unmutated copy): {len(red)} failed")
        else:
            ok = any(want in l for l in red)
            print(f"{'PASS' if ok else 'FAIL'}  {name} ({what}): {len(red)} checks red; the named check {'is red' if ok else 'is NOT red'}: {want!r}")
        bad += not ok
print(f"{bad} failed")
sys.exit(1 if bad else 0)
