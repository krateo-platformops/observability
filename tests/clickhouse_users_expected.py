"""What this checkout declares for ClickHouse users and their grants, shared by
tests/clickhouse-users-docker.py (which proves the fixture against the rendered chart and a real
ClickHouse on every change) and tests/clickstack-upgrade-kind.py (which compares an upgraded cluster
with it). No third-party imports: the kind job runs without PyYAML.
"""
import json
import os
import pathlib
import re
import subprocess
import tempfile
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

# Every user's grants, byte for byte: the rendered `grants` list and the database's SHOW GRANTS.
GRANTS_FIXTURE = "tests/fixtures/clickhouse-users-grants.json"


def parse_grant(stmt):
    """'GRANT a, b ON x, c ON y' -> {x: {a, b}, y: {c}}. Privilege lists never contain ' ON '."""
    body = re.sub(r"\s+", " ", stmt).strip()
    if not body.startswith("GRANT "):
        return None
    body = body[len("GRANT "):]
    out = {}
    for m in re.finditer(r"\s*(.+?)\s+ON\s+(`[^`]+`|[\w.*]+)\s*(?:,|$)", body):
        out.setdefault(m.group(2), set()).update(p.strip() for p in _split_privs(m.group(1)))
    return out


def _split_privs(s):
    """Split on commas outside parentheses: a column grant is `SELECT(a, b)`."""
    out, depth, cur = [], 0, ""
    for ch in s:
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


def _norm_priv(p):
    """`SELECT(b, a)` -> `SELECT(a, b)`: the column list is a set, whatever order it is written or printed in."""
    p = p.strip().replace("ALTER MODIFY TTL", "ALTER TTL").replace("ALTER MODIFY SETTING", "ALTER SETTINGS").replace("ALTER MODIFY ORDER BY", "ALTER ORDER BY")
    if "(" in p and p.endswith(")"):
        head, cols = p[:-1].split("(", 1)
        p = f"{head.strip()}({', '.join(sorted(c.strip() for c in cols.split(',')))})"
    return p


def privset(s):
    return {_norm_priv(p) for p in _split_privs(s)}


def fixture(root):
    return json.loads((pathlib.Path(root) / GRANTS_FIXTURE).read_text())


def declared_users(root):
    """Every user ClickHouse should hold: the chart's users.d entries plus the built-in `default`."""
    return sorted(set(fixture(root)["rendered"]) | {"default"})


def declared_grants(root):
    """user -> SHOW GRANTS lines as the database prints them, for the users the fixture's SHOW GRANTS
    covers (every password user; `default` and the passwordless exec_reader have no line there)."""
    return fixture(root)["show_grants"]


def declared_privileges(root, user):
    """user -> {object: privileges} from the rendered `grants` statement, or None."""
    g = fixture(root)["rendered"].get(user) or []
    out = {}
    for item in g:
        for o, p in (parse_grant(item["query"]) or {}).items():
            out.setdefault(o, set()).update(privset(", ".join(p)))
    return out or None


def lines_to_privileges(lines):
    """SHOW GRANTS lines ('GRANT a, b ON x TO user') -> {object: privileges}."""
    out = {}
    for l in lines:
        m = re.match(r"GRANT (.+?) ON (`[^`]+`|[\w.*]+) TO \S+$", l.strip())
        if m:
            out.setdefault(m.group(2), set()).update(privset(m.group(1)))
    return out


def apply_schema(container, data, user, password, attempts=3, path=None, page_ddl_password=None):
    """Run the chart's schema applier (the schema ConfigMap's `data`: apply.sh and the step files) inside a ClickHouse container, as the
    schema Job does: clickhouse-client with CLICKHOUSE_PASSWORD from the environment. Returns (exit code, the script's log).
    page_ddl_password: the second login's password (the pod has it as PAGE_DDL_PASSWORD, 0.1.129); the steps of the audit page name it."""
    d = tempfile.mkdtemp(prefix="ch-schema-")
    try:
        for k, v in data.items():
            with open(os.path.join(d, k), "w") as f:
                f.write(v)
        subprocess.run(["docker", "exec", container, "rm", "-rf", "/schema"], check=True, capture_output=True)
        subprocess.run(["docker", "cp", d, f"{container}:/schema"], check=True, capture_output=True)
    finally:
        for k in os.listdir(d):
            os.unlink(os.path.join(d, k))
        os.rmdir(d)
    env = ["-e", "CH_HOST=127.0.0.1", "-e", f"CH_USER={user}", "-e", f"CLICKHOUSE_PASSWORD={password}",
           "-e", "SCHEMA_BACKOFF=1", "-e", f"SCHEMA_ATTEMPTS={attempts}"]
    if page_ddl_password:
        env += ["-e", "PAGE_DDL_USER=page_ddl", "-e", f"PAGE_DDL_PASSWORD={page_ddl_password}"]
    if path:
        env += ["-e", f"PATH={path}"]
    p = subprocess.run(["docker", "exec", *env, container, "sh", "/schema/apply.sh"], capture_output=True, text=True)
    return p.returncode, p.stderr
