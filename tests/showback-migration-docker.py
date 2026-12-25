#!/usr/bin/env python3
"""Does showback release TO start on the schema release FROM left, as the ClickHouse user this chart gives it?

showback runs its schema migration at startup (Store.Migrate) as showback_app. A release that needs a privilege the chart's one grants
statement lacks does not migrate and crash-loops (0.13.2 needed ALTER MODIFY ORDER BY and ALTER VIEW MODIFY QUERY; found on a cluster).
This test is the gate for that: for any pair of showback release tags (or full commit SHAs, for a candidate before its tag),
  1. ClickHouse (the image the chart pins) is started with an `admin` user and no `default`;
  2. release FROM's own Store.Migrate builds its schema as admin, and a few usage rows are inserted;
  3. showback_app is created with EXACTLY the statement tests/fixtures/clickhouse-users-grants.json holds for it (the statement the
     chart renders: tests/clickhouse-users-docker.py holds the fixture equal to the render and to the server's SHOW GRANTS);
  4. release TO's Store.Migrate runs as showback_app, twice. Both must return nil and log "schema migrated".
The tags come from tests/showback-migration.txt or --from/--to (a workflow input), never from this file's logic. showback is public:
its source is read at the two tags from GitHub (a partial clone, blobs on demand). Needs docker, git, go, openssl.

Run: python3 tests/showback-migration-docker.py [repo-root] [--from TAG] [--to TAG] [--statement GRANT...] [--repo URL] [--keep]
     --statement replaces the fixture's statement (a control: the previous statement must FAIL for a release that needs more).
Exit 0 = Migrate succeeded twice, 1 = it did not (the error is printed, never a password).
"""
import argparse
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # the image tests/clickhouse-users-docker.py pins
REPO = "https://github.com/krateo-platformops/showback.git"
# Dropped into internal/store of a showback checkout (package store: the migration is a method of an unexported-field Store).
GO_TEST = r'''package store

import (
	"bytes"
	"context"
	"log/slog"
	"os"
	"strings"
	"testing"
)

func TestGateMigrate(t *testing.T) {
	var buf bytes.Buffer
	st, err := Open(Config{Addr: os.Getenv("GATE_ADDR"), Database: "showback", Username: os.Getenv("GATE_USER"), Password: os.Getenv("GATE_PW"), RawMonths: 13},
		slog.New(slog.NewTextHandler(&buf, nil)))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	for i := 1; i <= 2; i++ {
		if err := st.Migrate(context.Background()); err != nil {
			t.Fatalf("GATE migrate run %d FAIL: %v", i, err)
		}
		if !strings.Contains(buf.String(), "schema migrated") {
			t.Fatalf("GATE migrate run %d FAIL: no \"schema migrated\" line", i)
		}
		t.Logf("GATE migrate run %d OK: schema migrated", i)
	}
}
'''


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--from", dest="frm")
    ap.add_argument("--to")
    ap.add_argument("--statement")
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    root = pathlib.Path(a.root).resolve()
    cfg = dict(re.findall(r"^(from|to):\s*(\S+)\s*$", (root / "tests/showback-migration.txt").read_text(), re.M))
    frm, to = a.frm or cfg.get("from"), a.to or cfg.get("to")
    # A release tag, or a full 40-hex commit (a candidate before its tag: the gate runs on the exact commit that will be tagged).
    ref_ok = lambda x: bool(x) and (re.fullmatch(r"v?\d+\.\d+\.\d+", x) or re.fullmatch(r"[0-9a-f]{40}", x))
    if not ref_ok(frm) or not ref_ok(to):
        sys.exit(f"need two release tags or full commit SHAs (from {frm!r}, to {to!r})")
    stmt = a.statement or json.loads((root / "tests/fixtures/clickhouse-users-grants.json").read_text())["rendered"]["showback_app"][0]["query"]
    if not stmt.startswith("GRANT ") or " TO " in stmt:
        sys.exit("the statement must be one GRANT without TO")
    admin_pw, app_pw = secrets.token_hex(8), secrets.token_hex(8)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="showback-migration-"))
    name = f"showback-migration-{secrets.token_hex(3)}"
    users = tmp / "users.d"
    users.mkdir()
    (users / "u.xml").write_text(
        f'<clickhouse><users><default remove="1"/><admin><password>{admin_pw}</password><networks><ip>::/0</ip></networks>'
        f"<profile>default</profile><quota>default</quota><access_management>1</access_management></admin></users></clickhouse>")
    ok = False
    try:
        for tag in (frm, to):
            wt = tmp / f"sb-{tag}"
            if not (tmp / "src").exists():
                r = run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", a.repo, str(tmp / "src")])
                if r.returncode:
                    sys.exit(f"clone failed: {r.stderr[-300:]}")
            r = run(["git", "-C", str(tmp / "src"), "worktree", "add", "-q", str(wt), tag])
            if r.returncode:
                sys.exit(f"no tag or commit {tag} in {a.repo}: {r.stderr[-300:]}")
            (wt / "internal/store/zz_gate_test.go").write_text(GO_TEST)
        r = run(["docker", "run", "-d", "--name", name, "-p", "127.0.0.1::9000", "-v", f"{users}:/etc/clickhouse-server/users.d:ro", IMAGE])
        if r.returncode:
            sys.exit(f"docker run failed: {r.stderr[-300:]}")
        port = run(["docker", "port", name, "9000/tcp"]).stdout.split(":")[-1].strip()
        cli = lambda sql: run(["docker", "exec", name, "clickhouse-client", "--user", "admin", f"--password={admin_pw}", "-q", sql])
        for _ in range(60):
            if cli("SELECT 1").returncode == 0:
                break
            time.sleep(1)
        else:
            sys.exit("ClickHouse did not start")

        def gate(tag, user, pw):
            env = {**os.environ, "GATE_ADDR": f"127.0.0.1:{port}", "GATE_USER": user, "GATE_PW": pw}
            r = run(["go", "test", "-p", "2", "./internal/store", "-run", "TestGateMigrate", "-count=1", "-v"], cwd=tmp / f"sb-{tag}", env=env)
            out = (r.stdout + r.stderr).replace(pw, "<redacted>").replace(admin_pw, "<redacted>").replace(app_pw, "<redacted>")
            return r.returncode == 0, [l.strip() for l in out.splitlines() if "GATE" in l or l.startswith(("FAIL", "ok", "---"))] or out.splitlines()[-8:]

        good, lines = gate(frm, "admin", admin_pw)
        print(f"[{frm} as admin: builds its schema] {'ok' if good else 'FAIL'}")
        print("\n".join("   " + l for l in lines))
        if not good:
            sys.exit(1)
        ins = cli("INSERT INTO showback.usage_records (record_id, org, tenant, blueprint, resource_id, metric, quantity, unit, window_start, window_end) VALUES "
                  "('g1','o','acme','b','g1','cpu',100,'core-hour','2026-01-05 00:00:00','2026-01-05 01:00:00'),"
                  "('g2','o','acme','b','g2','llm_cost_usd',0.75,'usd','2026-01-05 00:00:00','2026-01-05 01:00:00')")
        if ins.returncode:
            sys.exit(f"seed insert failed: {ins.stderr[-300:]}")
        for sql in (f"CREATE USER showback_app IDENTIFIED BY '{app_pw}'", f"{stmt} TO showback_app"):
            r = cli(sql)
            if r.returncode:
                sys.exit(f"setup failed: {r.stderr[-300:].replace(app_pw, '<redacted>')}")
        print(f"[showback_app holds exactly] {cli('SHOW GRANTS FOR showback_app').stdout.strip()}".replace("\n", "\n   "))
        ok, lines = gate(to, "showback_app", app_pw)
        print(f"[{to} migrates the {frm} schema as showback_app, twice] {'ok' if ok else 'FAIL'}")
        print("\n".join("   " + l for l in lines))
    finally:
        if not a.keep:
            run(["docker", "rm", "-f", name])
            run(["rm", "-rf", str(tmp)])
    print("\n0 failure(s)" if ok else "\n1 failure(s)")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
