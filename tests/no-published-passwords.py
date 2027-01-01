#!/usr/bin/env python3
"""No chart renders a published default credential. Permanent test (0.1.112).

Every chart under charts/ is rendered with its default values (helm template). The credentials a vendored dependency publishes
as its own defaults are read, at run time, from the vendored archives' values.yaml: clickstack's `clickstack.secrets`, and every
other non-empty string a vendored subchart's values name as a password (key matches pass(word|wd)). Nothing here is a literal of
this repository, so a new dependency release is read as it comes.

A hit is a published value found as:
  - a Secret's data or stringData value (decoded), under any key but a user or object name (a published password can be the same
    word as a user name: `username: <word>` is not a password);
  - the value of a field whose key names a credential (password, passwd, pwd, secret, token, apikey), in any object, or of an env
    entry whose NAME does;
  - the password of a URL's userinfo (scheme://user:VALUE@host) or of a JSON/YAML text field ("password": "VALUE") in any string.
Substrings are never compared. Output carries only kind, name and key, never a value.

There is no exception any more (0.1.123): HYPERDX_API_KEY in clickstack-secret, upstream's row of x's in the shape of a key, is replaced by a
word that says what it is. The last check holds that: not empty (HyperDX starts its own telemetry only when it is not empty), not the
published value, not in the shape of a key.

Controls first: values planted into copies of the rendered objects, each in a different place, must be found, and an untouched
render of a planted object must not; a test that finds nothing proves nothing.

Run: python3 tests/no-published-passwords.py [repo-root]       Exit 0 = no hit, 1 = a hit or a failed control.
"""
import base64
import copy
import hashlib
import json
import pathlib
import re
import subprocess
import sys

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vendored import default_values, published_secrets  # noqa: E402

CRED_KEY = re.compile(r"(pass(word|wd)?|pwd|secret|token|api[-_]?key)", re.I)
NOT_A_PASSWORD_KEYS = {"username", "user", "name", "db", "profile", "role", "roles"}
EXCEPTIONS = {}   # none: see the module docstring
# Charts that refuse to render without a value the caller must give, and the message that proves that is why.
# A chart that also refuses this namespace is rendered in another one, with its ci values.
REFUSES = {"otel-collector-export": "destinations is empty", "krateo-page-monitor": "portalUrl is required",
           "krateo-otlp-receiver": "tls.existingSecret.name is required"}
ELSEWHERE = {"krateo-otlp-receiver": ("receiver", "ci/default-values.yaml")}

failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        failures.append(msg)
    return ok


def render(root, chart, values=None):
    ns = ELSEWHERE[chart][0] if chart in ELSEWHERE else "krateo-system"
    r = subprocess.run(["helm", "template", "t", str(root / "charts" / chart), "-n", ns, *(["-f", str(root / "charts" / chart / values)] if values else [])], capture_output=True, text=True)
    return r, [x for x in yaml.safe_load_all(r.stdout) if x] if r.returncode == 0 else []


def published(root):
    """value -> where it was published, from the vendored archives."""
    out = {}
    for k, v in published_secrets(root / "charts/krateo-observability").items():
        out[v] = f"clickstack.secrets.{k}"
    for archive in sorted((root / "charts").glob("*/charts/*.tgz")):
        name = archive.name.rsplit("-", 1)[0]
        vals = default_values(archive.parent.parent, name)

        def walk(o, path):
            if isinstance(o, dict):
                for k, x in o.items():
                    walk(x, path + [str(k)])
            elif isinstance(o, str) and path and re.search(r"pass(word|wd)", path[-1], re.I) and len(o) >= 3 and "{{" not in o:
                out.setdefault(o, f"{name}:{'.'.join(path)}")
        walk(vals, [])
    return out


def hits_in(doc, pub):
    """[(kind, name, key)] for every published value in one rendered object."""
    kind, name = doc.get("kind", "?"), (doc.get("metadata") or {}).get("name", "?")
    found = []

    def text_hits(s, key):
        for v in pub:
            if re.search(r"://[^/:@\s]*:" + re.escape(v) + r"@", s) or re.search(r"[\"']?(password|passwd|pwd)[\"']?\s*[:=]\s*[\"']" + re.escape(v) + r"[\"']", s, re.I):
                found.append((kind, name, key))

    def walk(o, path, in_env_with_cred_name=False):
        key = str(path[-1]) if path else ""
        if isinstance(o, dict):
            env_cred = "name" in o and isinstance(o.get("name"), str) and CRED_KEY.search(o["name"]) and "value" in o
            for k, x in o.items():
                walk(x, path + [k], env_cred and k == "value")
            return
        if isinstance(o, list):
            for i, x in enumerate(o):
                walk(x, path + [i])
            return
        if not isinstance(o, str):
            return
        text_hits(o, key)
        if o in pub and (CRED_KEY.search(key) or in_env_with_cred_name) and key not in NOT_A_PASSWORD_KEYS:
            found.append((kind, name, key))

    body = {k: v for k, v in doc.items() if k not in ("data", "stringData")}
    walk(body, [])
    if kind == "Secret":
        for part in ("data", "stringData"):
            for k, v in (doc.get(part) or {}).items():
                val = v
                if part == "data":
                    try:
                        val = base64.b64decode(v, validate=True).decode()
                    except Exception:  # noqa: BLE001
                        val = v
                if k not in NOT_A_PASSWORD_KEYS and val in pub:
                    found.append((kind, name, k))
                text_hits(val, k)
    elif kind == "ConfigMap":
        for k, v in (doc.get("data") or {}).items():
            if isinstance(v, str):
                text_hits(v, k)
                if v in pub and CRED_KEY.search(k):
                    found.append((kind, name, k))
    return sorted(set(found))


def controls(pub):
    word = sorted(pub)[0]
    secret = {"kind": "Secret", "metadata": {"name": "planted"}, "data": {"k": base64.b64encode(word.encode()).decode(), "username": base64.b64encode(word.encode()).decode()}}
    check(hits_in(secret, pub) == [("Secret", "planted", "k")], "control: a Secret data value that is a published value is found (and a username of the same word is not)")
    check(hits_in({"kind": "Secret", "metadata": {"name": "planted"}, "stringData": {"k": word}}, pub) == [("Secret", "planted", "k")],
          "control: a Secret stringData value is found")
    cluster = {"kind": "ClickHouseCluster", "metadata": {"name": "planted"}, "spec": {"settings": {"users": {"u": {"password": word}}}}}
    check(hits_in(cluster, pub) == [("ClickHouseCluster", "planted", "password")], "control: a password field in a custom resource is found")
    env = {"kind": "Deployment", "metadata": {"name": "planted"}, "spec": {"env": [{"name": "DB_PASSWORD", "value": word}]}}
    check(hits_in(env, pub) == [("Deployment", "planted", "value")], "control: an env entry named like a credential is found")
    cm = {"kind": "ConfigMap", "metadata": {"name": "planted"}, "data": {"uri": f"mongodb://u:{word}@host:27017/db", "json": json.dumps([{"password": word}])}}
    check(hits_in(cm, pub) == [("ConfigMap", "planted", "json"), ("ConfigMap", "planted", "uri")], "control: a URL userinfo and a JSON password in a ConfigMap are found")
    clean = {"kind": "ConfigMap", "metadata": {"name": "planted"}, "data": {"note": f"the user {word} logs in", "username": word}}
    check(hits_in(clean, pub) == [], "control: the same word as a user name, or inside a sentence, is not a hit")
    user = {"kind": "MongoDBCommunity", "metadata": {"name": "planted"}, "spec": {"users": [{"name": word, "db": word}]}}
    check(hits_in(user, pub) == [], "control: a user and database NAME that is the same word is not a hit")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    pub = published(root)
    check(len(pub) >= 2 and all(len(v) >= 3 for v in pub), f"{len(pub)} published values read from the vendored archives ({', '.join(sorted(set(pub.values())))})")
    controls(pub)
    # The template's list of hashes is these values' hashes plus the empty string's.
    tpl = (root / "charts/krateo-observability/templates/_published-passwords.tpl").read_text()
    listed = set(re.findall(r"^- ([0-9a-f]{64})$", tpl, re.M))
    secrets_ = published_secrets(root / "charts/krateo-observability")
    want = {hashlib.sha256(v.encode()).hexdigest() for k, v in secrets_.items() if k != "HYPERDX_API_KEY"} | {hashlib.sha256(b"").hexdigest()}
    check(listed == want, f"templates/_published-passwords.tpl lists exactly the hashes of the vendored defaults and the empty string ({len(listed)} vs {len(want)})")
    rendered = 0
    for chart in sorted(p.name for p in (root / "charts").iterdir() if (p / "Chart.yaml").is_file()):
        r, docs = render(root, chart)
        if r.returncode != 0:
            check(chart in REFUSES and REFUSES[chart] in r.stderr, f"{chart}: refuses to render without a value it needs ({REFUSES.get(chart, 'NOT EXPECTED')}), as it does by design")
            if chart not in ELSEWHERE:
                continue
            r, docs = render(root, chart, ELSEWHERE[chart][1])
            if not check(r.returncode == 0 and len(docs) > 0, f"{chart}: renders with {ELSEWHERE[chart][1]}"):
                continue
        rendered += 1
        hits = [h for d in docs for h in hits_in(d, pub)]
        allowed = [h for h in hits if h in EXCEPTIONS]
        bad = [h for h in hits if h not in EXCEPTIONS]
        for kind, name, key in bad:
            print(f"HIT  {chart}: {kind} {name} key {key}")
        check(not bad, f"{chart}: {len(docs)} objects, no published credential" + (f" ({len(allowed)} documented exception)" if allowed else ""))
    check(rendered >= 10, f"{rendered} charts rendered with their defaults")
    # HYPERDX_API_KEY: a word that says what it is, never empty, never upstream's value, never in the shape of a key.
    _, docs = render(root, "krateo-observability")
    hx = next((d for d in docs if d["kind"] == "Secret" and d["metadata"]["name"] == "clickstack-secret"), {})
    got = (hx.get("stringData") or {}).get("HYPERDX_API_KEY") or base64.b64decode((hx.get("data") or {}).get("HYPERDX_API_KEY", "") or "").decode()
    check(bool(got), "HYPERDX_API_KEY is not empty (HyperDX starts its own telemetry only when it is)")
    check(got != secrets_.get("HYPERDX_API_KEY"), "HYPERDX_API_KEY is not upstream's published placeholder")
    check(re.fullmatch(r"[A-Za-z]+(-[A-Za-z]+)*", got or "") is not None and not re.search(r"(.)\1{5,}", got or ""),
          "HYPERDX_API_KEY is words and dashes only (a valid header value), no repeated run, not in the shape of a key")
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
