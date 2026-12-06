#!/usr/bin/env python3
"""Self-test for hack/public-text-check.py: the planted control must fire when the matcher is dead.

Run: python3 tests/public-text-check.py
"""
import contextlib
import importlib.util
import io
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ptc", ROOT / "hack" / "public-text-check.py")
ptc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ptc)

failures = []


def check(name, cond, detail=""):
    print("%-4s %s %s" % ("ok" if cond else "FAIL", name, detail))
    if not cond:
        failures.append(name)


def run():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = ptc.main([str(ROOT)])
    return rc, buf.getvalue()


# 1. The real matcher catches the planted leak, and the leak is not in any tracked file.
check("planted leak is found by the real matcher", len(ptc.control_findings()) >= 3, str(len(ptc.control_findings())))
rc, out = run()
check("working matcher: control passes and the repo is clean", rc == 0 and "planted control caught" in out, out.strip().splitlines()[-1])

# 1b. A conflict marker is flagged in either direction, only at the start of a line, and a bare
# run of equals signs (a markdown heading underline) is not. Built at run time: no file holds one.
def marker_findings(text):
    found = []
    ptc.scan("(marker control)", text, {}, set(), found)
    return [f for f in found if "git conflict marker" in f]


check("marker: closing marker flagged", len(marker_findings(">" * 7 + " abc1234 (fix)\n")) == 1)
check("marker: opening marker flagged", len(marker_findings("<" * 7 + " HEAD\n")) == 1)
check("marker: flagged after other lines", len(marker_findings("text\n\n" + ">" * 7 + " x\n")) == 1)
check("marker: setext underline not flagged", marker_findings("Title\n" + "=" * 7 + "\n" + "=" * 12 + "\n") == [])
check("marker: mid-line and indented text not flagged",
      marker_findings("a " + ">" * 7 + " b\n  " + ">" * 7 + " b\n" + ">" * 7 + "\n") == [])
check("marker: control string contains one", any("git conflict marker" in f for f in ptc.control_findings()))

# 1c. A temp git repository holding a planted marker file fails the whole check, and the clean one passes.
import subprocess
import tempfile
with tempfile.TemporaryDirectory() as d:
    subprocess.run(["git", "init", "-q", d], check=True)
    pathlib.Path(d, "a.md").write_text("ok\n" + "=" * 7 + "\n")
    pathlib.Path(d, "b.md").write_text("one\n" + ">" * 7 + " afbdc4d (msg)\n")
    subprocess.run(["git", "-C", d, "add", "."], check=True)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = ptc.main([d])
    check("marker: planted file in a temp repo fails with its line", rc == 1 and "FAIL b.md:2: git conflict marker" in buf.getvalue()
          and "a.md" not in buf.getvalue().replace("planted", ""), buf.getvalue().strip().splitlines()[-2])

# 1d. Dependabot's pull request text only warns, its files still fail, and nobody else gets the skip.
leak = "quoted upstream commit: " + "R" + "5" + " done\n"
with tempfile.TemporaryDirectory() as d:
    subprocess.run(["git", "init", "-q", d], check=True)
    pathlib.Path(d, "a.md").write_text("ok\n")
    subprocess.run(["git", "-C", d, "add", "."], check=True)
    body = pathlib.Path(d, "..", pathlib.Path(d).name + "-body.txt")
    body.write_text(leak)

    def run_pr(author, *extra):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ptc.main([d, "--pr-text", str(body)] + (["--pr-author", author] if author else []) + list(extra))
        return rc, buf.getvalue()

    rc, out = run_pr("dependabot[bot]")
    check("dependabot body with a code: passes, with the WARN line printed",
          rc == 0 and "WARN (dependabot text, not blocking) (text)" in out and "FAIL" not in out, out.strip().splitlines()[-1])
    rc, out = run_pr("someone")
    check("other author, same body: fails", rc == 1 and "FAIL (text)" in out)
    rc, out = run_pr("")
    check("no author, same body: fails", rc == 1)
    rc, out = run_pr("dependabot[bot]", "--text", str(body))
    check("dependabot, same text under --text: still fails", rc == 1 and "FAIL (text)" in out)
    pathlib.Path(d, "a.md").write_text(leak)
    rc, out = run_pr("dependabot[bot]")
    check("dependabot, a changed file with a code: still fails", rc == 1 and "FAIL a.md:1" in out)
    body.unlink()

# 2. scan() stubbed to find nothing: exit 2 with the message, before any file is read.
real_scan = ptc.scan
ptc.scan = lambda *a, **k: None
rc, out = run()
ptc.scan = real_scan
check("stubbed scan: exit 2", rc == 2, out.strip())
check("stubbed scan: says the matcher is broken", "found nothing in a planted leak: the matcher is broken" in out)
check("stubbed scan: no file was scanned", "tracked files" not in out)

# 3. Every pattern emptied: same refusal.
saved = ptc.PATTERNS[:], ptc.ALLOWABLE[:]
ptc.PATTERNS[:], ptc.ALLOWABLE[:] = [], []
rc, out = run()
ptc.PATTERNS[:], ptc.ALLOWABLE[:] = saved
check("empty pattern lists: exit 2", rc == 2, out.strip())

# 4. Restored, the check works again.
check("restored: exit 0", run()[0] == 0)

sys.exit(1 if failures else 0)
