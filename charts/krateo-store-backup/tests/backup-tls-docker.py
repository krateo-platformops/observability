#!/usr/bin/env python3
"""krateo-store-backup with clickhouse.tls: the chart's own backup container, rendered with the switch on, against a ClickHouse that has ONLY the encrypted ports
(9440 and 8443) and a test CA, with a real object store (MinIO). The BACKUP is the server's own upload to the store; what is TLS here is every query the job sends.

  1. right CA: the run succeeds, its metadata.json is in the store with the table counts, and every query of the backup user in the server's log came over the encrypted port
  2. control, wrong CA: the run fails with reason clickhouse_unreachable, writes nothing to the store, and the stage's output names the certificate
  3. off (the default): the same set against this server fails the same way a plain client must (CH_PORT 9000 is closed), which shows the switch is what makes it work

Run: python3 charts/krateo-store-backup/tests/backup-tls-docker.py        Needs docker, helm, openssl, PyYAML. Exit 0 = all passed.
"""
import hashlib
import json
import os
import pathlib
import re
import shutil
import sys
import time

import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
SET = {"name": "audit", "databases": ["appdb"], "tables": [], "schedule": "0 * * * *", "mode": "full", "retentionDays": 30}
TLS_WORDS = re.compile(r"certificate|SSL|TLS|verify|handshake|unknown authority|X509|openssl", re.I)


class TlsLab(lab.Lab):
    """The lab's server with only the encrypted ports. The admin and the backup user are defined in users.d (the image entrypoint, which would create them,
    starts a server on the plain port, which this one does not have)."""

    def start(self, grants=True):
        lab.ensure_s3cli()
        lab.sh("docker", "network", "create", self.net)
        self.created.append(("network", self.net))
        lab.sh("docker", "run", "-d", "--name", self.s3, "--network", self.net, "-p", "127.0.0.1::9000", "--tmpfs", "/data",
               "-e", "MINIO_BROWSER=off", "-e", f"MINIO_ROOT_USER={self.root_key}", "-e", f"MINIO_ROOT_PASSWORD={self.root_secret}", lab.MINIO, "server", "/data")
        self.created.append(("container", self.s3))
        pki, cfgd, usersd = self.tmp / "pki", self.tmp / "config.d", self.tmp / "users.d"
        for d in (pki, cfgd, usersd):
            d.mkdir()
        self.ca_good, self.ca_bad = self.tmp / "ca-good", self.tmp / "ca-bad"
        for d, cn in ((self.ca_good, "test-ca"), (self.ca_bad, "other-ca")):
            d.mkdir()
            lab.sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "ca.key"), "-out", str(d / "ca.crt"), "-days", "2", "-subj", f"/CN={cn}")
        lab.sh("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(pki / "server.key"), "-out", str(pki / "server.csr"), "-subj", "/CN=clickhouse")
        (pki / "san.cnf").write_text(f"subjectAltName=DNS:{self.srv},DNS:localhost\n")
        lab.sh("openssl", "x509", "-req", "-in", str(pki / "server.csr"), "-CA", str(self.ca_good / "ca.crt"), "-CAkey", str(self.ca_good / "ca.key"), "-CAcreateserial",
               "-out", str(pki / "server.crt"), "-days", "2", "-extfile", str(pki / "san.cnf"))
        shutil.copy(self.ca_good / "ca.crt", pki / "ca.crt")
        (pki / "client.xml").write_text("<clickhouse><openSSL><client><caConfig>/pki/ca.crt</caConfig><verificationMode>strict</verificationMode></client></openSSL></clickhouse>")
        (cfgd / "tls.xml").write_text("""<clickhouse>
  <tcp_port remove="1"/><http_port remove="1"/><interserver_http_port remove="1"/><mysql_port remove="1"/><postgresql_port remove="1"/>
  <tcp_port_secure>9440</tcp_port_secure><https_port>8443</https_port><listen_host>0.0.0.0</listen_host>
  <openSSL><server><certificateFile>/pki/server.crt</certificateFile><privateKeyFile>/pki/server.key</privateKeyFile><verificationMode>none</verificationMode>
    <loadDefaultCAFile>true</loadDefaultCAFile><cacheSessions>true</cacheSessions><preferServerCiphers>true</preferServerCiphers></server></openSSL>
</clickhouse>""")
        (usersd / "admin.xml").write_text(f"<clickhouse><users><admin><password_sha256_hex>{hashlib.sha256(self.ch_admin_pw.encode()).hexdigest()}</password_sha256_hex>"
                                          "<networks><ip>::/0</ip></networks><profile>default</profile><access_management>1</access_management></admin></users></clickhouse>")
        (usersd / "backup.yaml").write_text(yaml.safe_dump({"profiles": {"backup_profile": self.profile},
            "users": {self.user: {"password_sha256_hex": hashlib.sha256(self.user_pw.encode()).hexdigest(), "profile": "backup_profile",
                                  "grants": [{"query": lab.grant_statement(None, self.databases, self.tables)}]}}}))
        for p in self.tmp.rglob("*"):
            os.chmod(p, 0o755 if p.is_dir() else 0o644)
        lab.sh("docker", "run", "-d", "--user", "101:101", "--name", self.srv, "--network", self.net, "-v", f"{pki}:/pki:ro", "-v", f"{cfgd}/tls.xml:/etc/clickhouse-server/config.d/tls.xml:ro",
               "-v", f"{usersd}/admin.xml:/etc/clickhouse-server/users.d/admin.xml:ro", "-v", f"{usersd}/backup.yaml:/etc/clickhouse-server/users.d/backup.yaml:ro",
               "--entrypoint", "clickhouse-server", lab.SERVER, "--config-file=/etc/clickhouse-server/config.xml")
        self.created.append(("container", self.srv))
        self.port = lab.sh("docker", "port", self.s3, "9000/tcp").stdout.split(":")[-1].strip()
        for _ in range(120):
            try:
                if lab.urllib.request.urlopen(f"http://127.0.0.1:{self.port}/minio/health/ready", timeout=2).status == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(1)
        for _ in range(120):
            if self.ch("SELECT 1", check=False) == "1":
                break
            time.sleep(1)
        else:
            cp = lab.sh("docker", "cp", f"{self.srv}:/var/log/clickhouse-server/clickhouse-server.err.log", "-", check=False)
            first = next((l for l in (cp.stdout or "").splitlines() if "<Error>" in l or "Code:" in l), "(no error line read)")
            raise RuntimeError("ClickHouse did not answer SELECT 1 over 9440 within 120 s; first error line of its error log: " + first[:500])
        self.aws("s3api", "create-bucket", "--bucket", lab.BUCKET)

    def ch(self, q, user=None, pw=None, check=True):
        user, pw = (user or "admin"), (pw or (self.ch_admin_pw if not user else self.user_pw))
        r = lab.sh("docker", "exec", self.srv, "clickhouse-client", "--config-file", "/pki/client.xml", "--secure", "--port", "9440", "--host", "localhost", "--user", user,
                   f"--password={pw}", "-q", q, check=False)
        if r.returncode != 0:
            if check:
                raise RuntimeError(f"clickhouse: {r.stderr[-400:]}")
            return "ERR " + (re.search(r"Code: (\d+)", r.stderr) or re.search(r"(.*)", r.stderr)).group(1)[:60]
        return r.stdout.strip()


L = TlsLab(databases=["appdb"], tables=[])
try:
    L.start()
    for q in ["CREATE DATABASE appdb", "CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts", "INSERT INTO appdb.events SELECT now(), number FROM numbers(500)"]:
        L.ch(q)
    base_values = L.sets_values([SET])
    tls_values = L.sets_values([SET], clickhouse={"host": L.srv, "user": L.user, "credentialsSecret": {"name": "chcreds"},
                                                  "tls": {"enabled": True, "caConfigMap": {"name": "internal-ca"}}})
    docs = L.render(tls_values)
    cm = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ConfigMap"}
    cj = next(d for d in docs if d["kind"] == "CronJob")
    pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    vols = {v["name"]: v for v in pod["volumes"]}
    ok("clickhouse-ca" in vols and "clickhouse-client" in vols, "the render has the CA and the client config volumes")
    cfg_name = vols["clickhouse-client"]["configMap"]["name"]

    def mounts(ca_dir, tag):
        d = L.tmp / f"tlsmounts-{tag}"
        (d / "ca").mkdir(parents=True)
        (d / "client").mkdir()
        shutil.copy(ca_dir / "ca.crt", d / "ca" / "ca.crt")
        (d / "client" / "config.xml").write_text(cm[cfg_name]["data"]["config.xml"])
        for p in d.rglob("*"):
            os.chmod(p, 0o755 if p.is_dir() else 0o644)
        return {"backup": ["-v", f"{d / 'ca'}:/etc/clickhouse-ca:ro", "-v", f"{d / 'client'}:/etc/clickhouse-client:ro"]}

    # 1. right CA
    rc, outs, line = L.run(docs, "audit", extra_mounts=mounts(L.ca_good, "good"))
    ok(rc == 0 and line and line["result"] == "success", "the backup runs over the encrypted port with the right CA", str(outs)[-800:])
    keys = L.keys("pre/audit/")
    ok(any(k.endswith("metadata.json") for k in keys), "the store holds the backup's metadata.json", keys[:5])
    if line:
        mj = json.loads(L.get(next(k for k in keys if k.endswith("metadata.json"))))
        ok(mj["tables"]["appdb.events"]["rows_after"] == 500, "metadata.json counts the 500 rows the job read through the server", mj.get("tables"))
    L.ch("SYSTEM FLUSH LOGS")
    secure = L.ch(f"SELECT is_secure, count() FROM system.query_log WHERE type = 'QueryFinish' AND user = '{L.user}' GROUP BY is_secure ORDER BY is_secure FORMAT TSV")
    ok(secure.strip() != "" and all(r.split("\t")[0] == "1" for r in secure.splitlines()), "every query of the backup user in the server's log was encrypted (is_secure, count)", secure)

    # 2. control: wrong CA
    before = len(L.keys("pre/audit/"))
    rc2, outs2, line2 = L.run(docs, "audit", extra_mounts=mounts(L.ca_bad, "bad"))
    text = "\n".join(o for _, _, o in outs2)
    ok(rc2 != 0 and line2 and line2["result"] == "failed" and line2["reason"] == "clickhouse_unreachable", "control, wrong CA: the run fails with reason clickhouse_unreachable", str(line2))
    ok(TLS_WORDS.search(text) is not None, "control, wrong CA: the output names the certificate", text[-600:])
    ok(len(L.keys("pre/audit/")) == before, "control, wrong CA: nothing was written to the store")

    # 3. off: the same set, the plain port, which this server does not have
    docs_off = L.render(base_values)
    rc3, outs3, line3 = L.run(docs_off, "audit")
    ok(rc3 != 0 and line3 and line3["result"] == "failed", "off: a plain client cannot reach this server (the switch is what makes it work)", str(line3))
finally:
    L.stop()
sys.exit(1 if ok.fails else 0)
