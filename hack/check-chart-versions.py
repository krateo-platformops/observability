#!/usr/bin/env python3
"""A chart whose packaged files changed since the last release must carry a new version.

usage: hack/check-chart-versions.py [--head REV] [--repo DIR]
       hack/check-chart-versions.py --self-test

release-oci publishes a chart version once. When the same version is built again it is published only if its contents equal what is
already published, so a changed comment in values.yaml under an old version stops the whole release (3.1.202). Nothing before the
release noticed it. This check compares, for every chart under charts/ (the same discovery as release-oci: a directory with a Chart.yaml;
the vendored subcharts sit deeper, as charts/<chart>/charts/*.tgz, and are part of the chart's package), the files that helm would pack
at --head (default HEAD) with those at the last release tag that is an ancestor of it (a tag N.N.N, the highest one reachable).

  red    a packaged file was added, removed or changed and `version` in Chart.yaml is the one of the tag (the chart, files and version are named)
  red    the version is LOWER than the one of the tag
  red    no release tag is reachable, or the clone is shallow: nothing can be compared, and never "green" for that
  green  the version is higher than the tag's, or nothing packaged changed, or the chart is new since the tag

A file that .helmignore leaves out does not count (a change under tests/ in a chart that ignores it stays green). .helmignore itself, and
Chart.yaml, do count: both are packed. The rules are helm's: blank lines and # comments skipped, `!` negates, a trailing / matches a
directory only, a pattern with no / matches the base name at any depth, a leading / anchors it at the chart root, `*` and `?` do not cross
a /, `**` does. A file under an ignored directory is ignored. Reads the git objects only: nothing is checked out and nothing is built.

Exit 0 = every chart is fine, 1 = at least one is not (or nothing could be compared).
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile

TAG = re.compile(r"^\d+\.\d+\.\d+$")


def git(repo, *args, check=True):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout


def vtuple(v):
    return tuple(int(x) for x in v.split("."))


def chart_version(text):
    m = re.search(r"^version:\s*[\"']?([^\"'\s#]+)", text, re.M)
    return m.group(1) if m else ""


def glob_re(pat):
    out, i = "", 0
    while i < len(pat):
        c = pat[i]
        if c == "*":
            if pat[i:i + 2] == "**":
                out += ".*"
                i += 2
                if pat[i:i + 1] == "/":
                    out = out[:-2] + "(?:.*/)?"
                    i += 1
                continue
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif c == "[":
            j = pat.find("]", i + 2)
            if j == -1:
                out += re.escape(c)
            else:
                body = pat[i + 1:j]
                if body[:1] == "!":
                    body = "^" + body[1:]
                out += "[" + body.replace("\\", "\\\\") + "]"
                i = j
        elif c == "\\" and i + 1 < len(pat):
            i += 1
            out += re.escape(pat[i])
        else:
            out += re.escape(c)
        i += 1
    return re.compile("^" + out + "$")


def parse_ignore(text):
    rules = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        if neg:
            line = line[1:]
        must_dir = line.endswith("/")
        line = line.rstrip("/")
        anchored = line.startswith("/")
        line = line.lstrip("/")
        if not line:
            continue
        basename = "/" not in line and not anchored
        rules.append((glob_re(line), neg, must_dir, basename))
    return rules


def ignored(rules, path):
    """path is relative to the chart root. A file is out when it, or a directory above it, is out (the last matching rule wins)."""
    parts = path.split("/")
    for k in range(1, len(parts) + 1):
        sub = "/".join(parts[:k])
        is_dir = k < len(parts)
        out = False
        for rx, neg, must_dir, basename in rules:
            if must_dir and not is_dir:
                continue
            target = parts[k - 1] if basename else sub
            if rx.match(target):
                out = not neg
        if out:
            return True
    return False


def packed(repo, rev, chart):
    """{path relative to the chart: blob id} of the files helm would pack at rev, or None when the chart does not exist there."""
    base = f"charts/{chart}/"
    out = git(repo, "ls-tree", "-r", rev, "--", base, check=False)
    files = {}
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        files[path[len(base):]] = meta.split()[2]
    if "Chart.yaml" not in files:
        return None
    rules = parse_ignore(git(repo, "show", f"{rev}:{base}.helmignore", check=False)) if ".helmignore" in files else []
    return {p: b for p, b in files.items() if not ignored(rules, p)}


def charts_at(repo, rev):
    out = git(repo, "ls-tree", "--name-only", rev, "charts/", check=False)
    return sorted(p.split("/", 1)[1] for p in out.split() if p.startswith("charts/"))


def last_release_tag(repo, rev):
    tags = [t for t in git(repo, "tag", "--merged", rev).split() if TAG.match(t)]
    return max(tags, key=vtuple) if tags else ""


def check(repo, rev="HEAD"):
    """Returns (problems, notes). A problem is one text per chart, or one for the whole run."""
    if git(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
        return ["the clone is shallow: the last release tag and its files cannot be compared. Fetch the whole history and the tags "
                "(actions/checkout with fetch-depth: 0)."], []
    tag = last_release_tag(repo, rev)
    if not tag:
        return [f"no release tag (N.N.N) is an ancestor of {rev}: nothing to compare with. Fetch the tags (git fetch --tags)."], []
    problems, notes = [], []
    for chart in charts_at(repo, rev):
        now = packed(repo, rev, chart)
        if now is None:
            continue
        before = packed(repo, tag, chart)
        if before is None:
            notes.append(f"{chart}: new since {tag}")
            continue
        v_now = chart_version(git(repo, "show", f"{rev}:charts/{chart}/Chart.yaml"))
        v_old = chart_version(git(repo, "show", f"{tag}:charts/{chart}/Chart.yaml"))
        try:
            lower = vtuple(v_now) < vtuple(v_old)
            same = vtuple(v_now) == vtuple(v_old)
        except ValueError:
            problems.append(f"{chart}: version {v_now!r} (at {tag}: {v_old!r}) is not N.N.N, so it cannot be compared")
            continue
        if lower:
            problems.append(f"{chart}: version {v_now} is LOWER than {v_old} at the last release {tag}")
            continue
        changed = sorted(p for p in set(now) | set(before) if now.get(p) != before.get(p))
        if changed and same:
            shown = ", ".join(changed[:8]) + (f" and {len(changed) - 8} more" if len(changed) > 8 else "")
            problems.append(f"{chart}: {len(changed)} packaged file(s) changed since {tag} but the version is still {v_now}: {shown}. "
                            f"Raise `version` in charts/{chart}/Chart.yaml (a comment counts: it is in the package).")
        else:
            notes.append(f"{chart}: {'changed, ' + v_old + ' -> ' + v_now if changed else 'unchanged'}")
    return problems, notes


# --- self-test: made-up repositories ---------------------------------------------------------------------------------------------

def _w(repo, path, text):
    p = os.path.join(repo, path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def _commit(repo, msg):
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", msg)


def _chart(repo, name, version="0.1.0", ignore="tests/\n"):
    _w(repo, f"charts/{name}/Chart.yaml", f"apiVersion: v2\nname: {name}\nversion: {version}\n")
    _w(repo, f"charts/{name}/values.yaml", "# a comment\nkey: 1\n")
    _w(repo, f"charts/{name}/templates/a.yaml", "kind: ConfigMap\n")
    _w(repo, f"charts/{name}/tests/t.yaml", "suite: x\n")
    _w(repo, f"charts/{name}/charts/sub-1.0.0.tgz", "vendored-v1")
    if ignore is not None:
        _w(repo, f"charts/{name}/.helmignore", ignore)


def self_test():
    fails = []

    def expect(label, repo, want_red, words=(), rev="HEAD"):
        problems, _ = check(repo, rev)
        text = " | ".join(problems)
        ok = bool(problems) == want_red and all(w in text for w in words)
        print(f"{'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"   got: {text or 'green'}"))
        if not ok:
            fails.append(label)

    def fresh(tmp, name, tagged=True, **kw):
        repo = os.path.join(tmp, name)
        os.makedirs(repo)
        git(repo, "init", "-q", "-b", "main")
        for k, v in (("user.name", "test"), ("user.email", "test@example.invalid"), ("tag.gpgsign", "false"), ("commit.gpgsign", "false")):
            git(repo, "config", k, v)
        _chart(repo, "alpha", **kw)
        _chart(repo, "beta")
        _commit(repo, "start")
        if tagged:
            git(repo, "tag", "-a", "-m", "release", "3.1.1")
        return repo

    with tempfile.TemporaryDirectory() as tmp:
        r = fresh(tmp, "comment")
        _w(r, "charts/alpha/values.yaml", "# a changed comment\nkey: 1\n")
        _commit(r, "comment")
        expect("a comment in values.yaml without a bump is red, naming chart, file and version", r, True, ("alpha", "values.yaml", "0.1.0"))

        r = fresh(tmp, "bump")
        _w(r, "charts/alpha/values.yaml", "# a changed comment\nkey: 1\n")
        _w(r, "charts/alpha/Chart.yaml", "apiVersion: v2\nname: alpha\nversion: 0.1.1\n")
        _commit(r, "comment and bump")
        expect("the same with a bump is green", r, False)

        r = fresh(tmp, "bumpseparate")
        _w(r, "charts/alpha/values.yaml", "key: 2\n")
        _commit(r, "change")
        _w(r, "charts/alpha/Chart.yaml", "apiVersion: v2\nname: alpha\nversion: 0.1.1\n")
        _commit(r, "bump later")
        _w(r, "charts/alpha/values.yaml", "key: 3\n")
        _commit(r, "change again under the already raised version")
        expect("a change under a version raised after the tag is green (it is not released yet)", r, False)

        r = fresh(tmp, "tests")
        _w(r, "charts/alpha/tests/t.yaml", "suite: changed\n")
        _w(r, "charts/alpha/tests/new.yaml", "suite: new\n")
        _commit(r, "tests only")
        expect("only tests/, which .helmignore leaves out, is green", r, False)

        r = fresh(tmp, "noignore", ignore=None)
        _w(r, "charts/alpha/tests/t.yaml", "suite: changed\n")
        _commit(r, "tests only, nothing ignored")
        expect("tests/ in a chart with no .helmignore is red (it is in the package)", r, True, ("alpha", "tests/t.yaml"))

        r = fresh(tmp, "helmignore")
        _w(r, "charts/alpha/.helmignore", "tests/\n")
        _commit(r, "same helmignore")
        _w(r, "charts/alpha/.helmignore", "# changed\ntests/\n")
        _commit(r, "helmignore itself changed")
        expect(".helmignore itself changed without a bump is red", r, True, (".helmignore",))

        r = fresh(tmp, "new")
        _chart(r, "gamma", version="0.0.1")
        _commit(r, "a new chart")
        expect("a chart that is new since the tag is green", r, False)

        r = fresh(tmp, "vendored")
        _w(r, "charts/alpha/charts/sub-1.0.0.tgz", "vendored-v2")
        _commit(r, "a vendored subchart changed")
        expect("a vendored subchart that changed is red (it is in the package)", r, True, ("alpha", "charts/sub-1.0.0.tgz"))

        r = fresh(tmp, "lower")
        _w(r, "charts/alpha/Chart.yaml", "apiVersion: v2\nname: alpha\nversion: 0.0.9\n")
        _commit(r, "lower")
        expect("a version lower than the tag's is red", r, True, ("alpha", "LOWER"))

        r = fresh(tmp, "notags", tagged=False)
        expect("no tags is red, with a clear text", r, True, ("no release tag",))

        r = fresh(tmp, "otherstags", tagged=False)
        git(r, "tag", "alpha-0.1.0")
        git(r, "tag", "3.1.2-rc.1")
        expect("tags that are not N.N.N (a chart tag, a candidate) do not count as a release", r, True, ("no release tag",))

        r = fresh(tmp, "shallow")
        _w(r, "charts/alpha/values.yaml", "key: 2\n")
        _commit(r, "second commit")
        s = os.path.join(tmp, "shallow-clone")
        git(tmp, "clone", "-q", "--depth", "1", "file://" + r, s)
        expect("a shallow clone is red, with a clear text", s, True, ("shallow",))

        r = fresh(tmp, "oldernew")
        _w(r, "charts/alpha/values.yaml", "key: 2\n")
        _commit(r, "change")
        git(r, "tag", "-a", "-m", "release", "3.1.2")
        expect("nothing changed since the last tag is green", r, False)
        _w(r, "charts/beta/values.yaml", "key: 5\n")
        _commit(r, "beta changed after 3.1.2")
        expect("only the chart that changed is named", r, True, ("beta",))
        problems, _ = check(r)
        if any("alpha" in p for p in problems):
            print("FAIL  an unchanged chart is named")
            fails.append("named")

        # helm's own rules, one by one
        rules = parse_ignore("# c\n\n*.md\n/top.txt\ndocs/\n!keep.md\nnested/**/x.txt\n")
        for path, want in (("README.md", True), ("a/b/README.md", True), ("keep.md", False), ("top.txt", True), ("a/top.txt", False),
                           ("docs/a.yaml", True), ("a/docs/a.yaml", True), ("docs", False), ("nested/p/q/x.txt", True), ("nested/x.txt", True),
                           ("templates/a.yaml", False)):
            got = ignored(rules, path)
            print(f"{'ok  ' if got == want else 'FAIL'}  .helmignore: {path} ignored={got}")
            if got != want:
                fails.append(f"rule {path}")
    print(f"\n{len(fails)} failure(s)")
    return 1 if fails else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        sys.exit(self_test())
    try:
        problems, notes = check(a.repo, a.head)
    except RuntimeError as e:
        print(f"RED  {e}")
        sys.exit(1)
    for n in notes:
        print(f"ok   {n}")
    for p in problems:
        print(f"RED  {p}")
    print(f"\n{len(problems)} chart(s) or run problem(s)")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
