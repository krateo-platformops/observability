#!/usr/bin/env python3
"""A pod template that names its ServiceAccount only sometimes names it in both fields.

usage: hack/check-service-account-fields.py [--self-test]

The API server keeps `serviceAccountName` and its older alias `serviceAccount` equal. A chart that names an account in one version, or under
one value, and not in another therefore writes both lines, with the same value, so that a change to the version or value without one leaves
no reference. This check reads the templates under charts/*/templates (not the vendored subcharts) and reports a `serviceAccountName:` line
  - that stands inside an `if` or `with` of its own (one that opens after the object's `kind:`), or
  - in a file that had a pod template at the last release tag (the tag hack/check-chart-versions.py compares with) and named none there, or
    named one under a condition,
unless the next line is `serviceAccount:` with the same value. It compares with the last release only, not with older ones, and it reads text: a
value that changes between two versions is not seen.

Exit 0 = nothing to report, 1 = at least one line, or no release tag to compare with.
"""
import importlib.util
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
NAME = re.compile(r"^\s*serviceAccountName:\s*(.+?)\s*$")
ALIAS = re.compile(r"^\s*serviceAccount:\s*(.+?)\s*$")
ACTION = re.compile(r"\{\{-?\s*(if|with|range|define|block|end)\b")


def lines_of(text):
    """The lines, with template comments blanked (they may span lines, and may hold words like `end`)."""
    return re.sub(r"\{\{-?\s*/\*.*?\*/\s*-?\}\}", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S).split("\n")


def names(text):
    """[(line number, under a condition, in both fields)] of every serviceAccountName line."""
    out, stack, kind = [], [], -1
    ls = lines_of(text)
    for i, line in enumerate(ls):
        if re.match(r"kind:", line):
            kind = i
        m = NAME.match(line)
        if m:
            alias = ALIAS.match(ls[i + 1]) if i + 1 < len(ls) else None
            out.append((i + 1, any(w in ("if", "with") and at > kind for w, at in stack), bool(alias and alias.group(1) == m.group(1))))
        for w in ACTION.findall(line):
            if w == "end":
                if stack:
                    stack.pop()
            else:
                stack.append((w, i))
    return out


def findings(text, before=None):
    """[(line number, why)]; `before` is the same file at the last release, or None when it is new."""
    then = names(before) if before is not None else []
    newly = before is not None and bool(re.search(r"^\s*containers:", before, re.M)) and (not then or any(cond for _, cond, _ in then))
    out = []
    for line, cond, both in names(text):
        if both:
            continue
        if cond:
            out.append((line, "names its ServiceAccount under a condition"))
        elif newly:
            out.append((line, "always names a ServiceAccount, and at the last release it did not"))
    return out


def self_test():
    head, pod = "{{- if .Values.on }}\nkind: CronJob\nspec:\n", "  containers: []\n"
    one, both = "  serviceAccountName: a\n", "  serviceAccountName: a\n  serviceAccount: a\n"
    cond = "{{- if .Values.x }}\n%s{{- end }}\n"
    cases = [
        ("always named", head + one + pod + "{{- end }}\n", head + one + pod, 0),
        ("under a condition", head + cond % one + pod, None, 1),
        ("under a condition, both fields", head + cond % both + pod, None, 0),
        ("both fields, different names", head + cond % both.replace("Account: a", "Account: b") + pod, None, 1),
        ("a condition that is closed before", head + cond % "  x: y\n" + one + pod, None, 0),
        ("a comment that says end", head + "{{- if .Values.x }}\n{{- /* the\n {{ end }} */}}\n" + one + "{{- end }}\n" + pod, None, 1),
        ("new since the last release", head + one + pod, head + pod, 1),
        ("new since the last release, both fields", head + both + pod, head + pod, 0),
        ("always, and under a condition at the last release", head + one + pod, head + cond % one + pod, 1),
        ("always and in both fields, and under a condition at the last release", head + both + pod, head + cond % one + pod, 0),
        ("a new file", head + one + pod, None, 0),
        ("a file without pods before", head + one + pod, "kind: ConfigMap\n", 0),
        ("under a condition in a helper", '{{- define "pod" }}\n' + cond % one + "{{- end }}\n", None, 1),
    ]
    bad = 0
    for what, now, before, want in cases:
        got = len(findings(now, before))
        bad += got != want
        print(f"{'ok  ' if got == want else 'FAIL'}  {what}: {got}")
    return bad


def main():
    if "--self-test" in sys.argv[1:]:
        return 1 if self_test() else 0
    spec = importlib.util.spec_from_file_location("chart_versions", ROOT / "hack/check-chart-versions.py")
    versions = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(versions)
    tag = versions.last_release_tag(str(ROOT), "HEAD")
    if not tag:
        print("no release tag (N.N.N) is an ancestor of HEAD: nothing to compare with. Fetch the tags (git fetch --tags).")
        return 1
    bad = seen = 0
    for f in sorted(p for p in ROOT.glob("charts/*/templates/**/*") if p.suffix in (".yaml", ".tpl")):
        rel, text = f.relative_to(ROOT).as_posix(), f.read_text()
        n = len(names(text))
        if not n:
            continue
        seen += n
        old = versions.git(str(ROOT), "ls-tree", tag, "--", rel, check=False).strip()
        for line, why in findings(text, versions.git(str(ROOT), "show", f"{tag}:{rel}") if old else None):
            bad += 1
            print(f"{rel}:{line}: {why}: add `serviceAccount:` with the same value on the next line")
    print(f"{seen} serviceAccountName line(s) read, compared with {tag}: {bad} to report")
    return 1 if bad or not seen else 0


if __name__ == "__main__":
    sys.exit(main())
