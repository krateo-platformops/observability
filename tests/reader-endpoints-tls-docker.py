#!/usr/bin/env python3
"""The two readers that take ClickHouse's address, login and CA from a Secret, over https, against the pinned ClickHouse image with a made-up CA.

Usage (a machine with docker, helm 3, openssl, python3-yaml): reader-endpoints-tls-docker.py <repo> [--results DIR]
The chart is rendered with clickhouseEndpoints on for both Secrets and the made-up CA as text. The test servers know the logins by the hashes of the same render. Then, with nothing but
the rendered Secret:
  portal   clickhouse-portal-endpoint the way snowplow 1.12.102 reads it (internal/resolvers/restactions/api: endpoints_cache.go extractEndpointFromSecret, endpoints_tls.go
           endpointTLSConfig and caPEMBytes): server-url, username and password as they stand; certificate-authority-data as PEM or as base64 of it, at most twice; only that CA is
           trusted; the server's name is the host of server-url and is looked for in the certificate's alternative names only; a Secret without the key, or with one that cannot be
           read, trusts the system's own authorities. PEM is read as strictly as Go's encoding/pem does: the BEGIN and the END line alone on their lines, base64 between.
  sandbox  clickhouse-sandbox-endpoint the way the sandbox check reads it: the three keys as files, an address that must begin with https, and the CA from a file of its own.
This is a reader written for this test and not either program: what it stands for is the form of the Secret, the CA and the names of the certificate.
Controls, each beside a read that succeeds: the CA of somebody else, no CA, a certificate for another name (the same server is accepted under that name), two CAs in one text (both
servers are accepted), and the switch off (http on 8123, accepted, and counted by the server as not secure).
"""
import base64
import http.client
import os
import pathlib
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import docker_guard  # noqa: E402

args = sys.argv[1:]
ROOT = pathlib.Path(args[0] if args and not args[0].startswith("--") else ".").resolve()
RES = pathlib.Path(args[args.index("--results") + 1]) if "--results" in args else pathlib.Path(tempfile.mkdtemp(prefix="readertls-results-"))
RES.mkdir(parents=True, exist_ok=True)
CHART = ROOT / "charts" / "krateo-observability"
WORK = pathlib.Path(tempfile.mkdtemp(prefix="readertls-"))
TAG = "readertls-" + uuid.uuid4().hex[:6]
RELEASE_NS = "krateo-system"
HOST = f"krateo-clickstack-clickhouse-clickhouse-headless.{RELEASE_NS}.svc"
OTHER = f"another-server.{RELEASE_NS}.svc"
PORTAL, SANDBOX = "clickhouse-portal-endpoint", "clickhouse-sandbox-endpoint"
ANSWERS = ("snowplow_reader 42", "sandbox-reader 42")
LOGINS = {"snowplow_reader": "clickhouse-snowplow-reader-credentials", "sandbox-reader": "sandbox-reader"}
FAILS, STARTED = [], []
LOG = (RES / "run.log").open("a")


def log(m):
    print(m, flush=True)
    LOG.write(m + "\n")
    LOG.flush()


def check(ok, what):
    log(("PASS " if ok else "FAIL ") + what)
    if not ok:
        FAILS.append(what)


def sh(*cmd, check_=True):
    p = subprocess.run(list(cmd), capture_output=True, text=True, cwd=WORK)
    if check_ and p.returncode:
        raise SystemExit(f"{' '.join(cmd[:3])} failed rc={p.returncode}: {(p.stderr or p.stdout)[-600:]}")
    return p


def image():
    img = yaml.safe_load((CHART / "values.yaml").read_text())["clickstack"]["clickhouse"]["cluster"]["spec"]["containerTemplate"]["image"]
    return f"{img.get('repository') or 'docker.io/clickhouse/clickhouse-server'}:{img['tag']}"


IMAGE = os.environ.get("CH_IMAGE") or image()


def make_ca(name):
    d = WORK / name
    d.mkdir()
    sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "ca.key"), "-out", str(d / "ca.crt"), "-days", "2", "-subj", f"/CN=made-up {name}")
    return d


def secrets(on, ca_text=""):
    """The Secrets of a render, decoded once as the API hands them to a program."""
    values = {"clickhouseTls": {"serverSecretsExist": True},
              "clickstack": {"clickhouse": {"cluster": {"spec": {"settings": {"tls": {"enabled": True, "serverCertSecret": {"name": "server-cert"}}}}}}},
              "clickhouseEndpoints": {"portal": {"tls": {"enabled": on}}, "sandbox": {"tls": {"enabled": on}}, "caCertificate": ca_text}}
    f = WORK / "values.yaml"
    f.write_text(yaml.safe_dump(values))
    out = sh("helm", "template", "krateo-observability", str(CHART), "-n", RELEASE_NS, "-f", str(f)).stdout
    return {d["metadata"]["name"]: {k: base64.b64decode(v) for k, v in (d.get("data") or {}).items()} for d in yaml.safe_load_all(out) if d and d["kind"] == "Secret"}


def server(name, ca, host, logins):
    """A ClickHouse with 8123 and 8443 whose certificate is for `host` and comes from `ca`; `logins`: {user: sha256 of the password}."""
    d = WORK / name
    (d / "pki").mkdir(parents=True)
    sh("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "pki/server.key"), "-out", str(d / "pki/server.csr"), "-subj", "/CN=clickhouse")
    (d / "pki/san.cnf").write_text(f"subjectAltName=DNS:{host}\nextendedKeyUsage=serverAuth\n")
    sh("openssl", "x509", "-req", "-in", str(d / "pki/server.csr"), "-CA", str(ca / "ca.crt"), "-CAkey", str(ca / "ca.key"), "-CAcreateserial", "-out", str(d / "pki/server.crt"),
       "-days", "2", "-extfile", str(d / "pki/san.cnf"))
    (d / "tls.xml").write_text("""<clickhouse><listen_host>0.0.0.0</listen_host><http_port>8123</http_port><https_port>8443</https_port>
  <openSSL><server><certificateFile>/pki/server.crt</certificateFile><privateKeyFile>/pki/server.key</privateKeyFile><verificationMode>none</verificationMode></server></openSSL>
</clickhouse>""")
    users = "".join(f"<{u}><password_sha256_hex>{h}</password_sha256_hex><networks><ip>::/0</ip></networks></{u}>" for u, h in logins.items())
    users += "<default><password></password><networks><ip>127.0.0.1</ip><ip>::1</ip></networks></default>"  # the test's own questions, from inside the container
    (d / "users.xml").write_text(f"<clickhouse><users>{users}</users></clickhouse>")
    for p in [WORK, d, *d.rglob("*")]:
        os.chmod(p, 0o755 if p.is_dir() else 0o644)
    # the key belongs to the server's own user (uid 101 in the image), set from inside a throwaway container
    sh("docker", "run", "--rm", "-u", "0", "-v", f"{d}/pki:/pki", "--entrypoint", "sh", IMAGE, "-c", "chown 101:101 /pki/server.key && chmod 600 /pki/server.key")
    box = f"{TAG}-{name}"
    STARTED.append(box)
    sh("docker", "run", "-d", "--name", box, "--user", "101:101", "-p", "127.0.0.1::8123", "-p", "127.0.0.1::8443", "-v", f"{d}/pki:/pki:ro",
       "-v", f"{d}/tls.xml:/etc/clickhouse-server/config.d/tls.xml:ro", "-v", f"{d}/users.xml:/etc/clickhouse-server/users.d/readers.xml:ro",
       "--entrypoint", "clickhouse-server", IMAGE, "--config-file=/etc/clickhouse-server/config.xml")
    for _ in range(90):
        if ask(box, "SELECT 1") == "1":
            return box
        time.sleep(1)
    raise SystemExit(f"the server {name} does not answer: {sh('docker', 'logs', '--tail', '20', box, check_=False).stderr[-1500:]}")


def ask(box, sql):
    return sh("docker", "exec", box, "clickhouse-client", "-q", sql, check_=False).stdout.strip()


def text_in(value):
    """The text behind one layer of base64, or '' when the value is not base64 of a text."""
    try:
        return base64.b64decode(value, validate=True).decode()
    except ValueError:
        return ""


def has_certificate(text):
    """pem.Decode of Go finds a certificate: BEGIN at the start of a line and alone on it, END likewise, and base64 in between."""
    for body in re.findall(rb"(?ms)^-----BEGIN CERTIFICATE-----[ \t\r]*\n(.*?)^-----END CERTIFICATE-----[ \t\r]*$", text):
        try:
            return bool(base64.b64decode(re.sub(rb"[ \t\r\n]", b"", body), validate=True))
        except ValueError:
            continue
    return False


def pem_of(ca):
    """caPEMBytes: PEM as it stands, or behind at most two layers of base64; None for anything else."""
    for _ in range(3):
        if has_certificate(ca):
            return ca.decode()
        try:
            ca = base64.b64decode(ca.replace(b"\n", b"").replace(b"\r", b""), validate=True)
        except ValueError:
            return None
    return None


def only(pem):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # the certificate is required and the name is checked; no authority but the given ones
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.hostname_checks_common_name = False  # as Go: the alternative names only
    ctx.load_verify_locations(cadata=pem)
    return ctx


def get(box, url, user, password, ctx, tag):
    """One GET with the login; the TCP connection goes to the port docker published for the port of the URL, everything else is the URL's: (answer, None) or (None, error)."""
    u = urllib.parse.urlsplit(url)
    con = http.client.HTTPConnection(u.hostname, u.port, timeout=30)
    try:
        raw = socket.create_connection(("127.0.0.1", docker_guard.published_port(box, u.port)), 30)
        con.sock = ctx.wrap_socket(raw, server_hostname=u.hostname) if u.scheme == "https" else raw
        login = base64.b64encode(user + b":" + password).decode()
        con.request("GET", "/?" + urllib.parse.urlencode({"query": "SELECT currentUser() || ' ' || toString(40 + 2)", "query_id": tag}), headers={"Authorization": "Basic " + login})
        r = con.getresponse()
        body = r.read().decode().strip()
        # only the two answers the test knows go on, so that no text from a server is printed
        answer = next((a for a in ANSWERS if a == body), "another answer")
        return (answer, None) if r.status == 200 else (None, RuntimeError(f"HTTP {r.status}"))
    except OSError as e:
        return None, e
    finally:
        con.close()


def portal(box, secret, tag):
    """A read as snowplow makes it from the Secret's data."""
    url = secret["server-url"].decode()
    ctx = None
    if url.startswith("https://"):
        pem = pem_of(secret.get("certificate-authority-data", b""))
        ctx = only(pem) if pem else ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return get(box, url, secret["username"], secret["password"], ctx, tag)


def sandbox(box, secret, ca_file, tag):
    """A read as the sandbox check makes it with its own TLS on: an address that is not https is refused before any call."""
    url = secret["server-url"].decode().rstrip("\r\n")
    if not url.startswith("https://"):
        return None, ValueError("not an https address")
    return get(box, url, secret["username"], secret["password"], only(ca_file.read_text()), tag)


def refused(err, codes):
    return isinstance(err, ssl.SSLCertVerificationError) and err.verify_code in codes


UNKNOWN_CA, WRONG_NAME = (18, 19, 20, 21), (62,)


def main():
    ca, somebody = make_ca("ca"), make_ca("somebody-else")
    pem, pem2 = (ca / "ca.crt").read_text(), (somebody / "ca.crt").read_text()
    on = secrets(True, pem)
    hashes = {u: on[s]["password_sha256_hex"].decode() for u, s in LOGINS.items()}
    right = server("right", ca, HOST, hashes)
    wrong_name = server("wrong-name", ca, OTHER, hashes)
    second = server("second-ca", somebody, HOST, hashes)

    for name, user in ((PORTAL, "snowplow_reader"), (SANDBOX, "sandbox-reader")):
        s = on[name]
        check(s["server-url"].decode() == f"https://{HOST}:8443" and s["username"].decode() == user, f"{name}: the address is https on 8443 and the login is {user}")
        check(text_in(s["certificate-authority-data"]) == pem, f"{name}: certificate-authority-data is the base64 text of the CA's PEM")
    p = on[PORTAL]
    got, err = portal(right, p, f"{TAG}-portal")
    check(got == "snowplow_reader 42", f"portal: read over https with address, login and CA of the Secret ({got}, {err})")
    got, err = sandbox(right, on[SANDBOX], ca / "ca.crt", f"{TAG}-sandbox")
    check(got == "sandbox-reader 42", f"sandbox: read over https with address and login of the Secret and the CA from a file ({got}, {err})")
    got, err = portal(right, on[SANDBOX], f"{TAG}-sandbox2")
    check(got == "sandbox-reader 42", f"sandbox: the CA in its Secret is the right one too ({got}, {err})")

    got, err = portal(second, p, f"{TAG}-c1")
    check(got is None and refused(err, UNKNOWN_CA), f"control: a server with the certificate of somebody else's CA is refused ({err})")
    other_ca = {**p, "certificate-authority-data": base64.b64encode(pem2.encode())}
    got, err = portal(right, other_ca, f"{TAG}-c2")
    check(got is None and refused(err, UNKNOWN_CA), f"control: the right server is refused with somebody else's CA in the Secret ({err})")
    got, err = portal(second, other_ca, f"{TAG}-c3")
    check(got == "snowplow_reader 42", f"control: with that CA its own server is accepted, so the CA decides ({got}, {err})")
    got, err = portal(right, {k: v for k, v in p.items() if k != "certificate-authority-data"}, f"{TAG}-c4")
    check(got is None and refused(err, UNKNOWN_CA), f"control: without the CA in the Secret the right server is refused ({err})")
    for n, (what, text) in enumerate((("no certificate", "none"), ("the right CA on one line", " ".join(pem.splitlines())), ("the right CA with an indented END line", pem.replace("-----END", "  -----END")))):
        got, err = portal(right, {**p, "certificate-authority-data": base64.b64encode(text.encode())}, f"{TAG}-c5{n}")
        check(got is None and refused(err, UNKNOWN_CA), f"control: with {what} in the Secret the right server is refused ({err})")
    got, err = portal(right, {**p, "certificate-authority-data": base64.b64encode(pem.replace("\n", "\r\n").encode())}, f"{TAG}-crlf")
    check(got == "snowplow_reader 42", f"control: the right CA with CRLF line ends is read ({got}, {err})")
    got, err = portal(wrong_name, p, f"{TAG}-c6")
    check(got is None and refused(err, WRONG_NAME), f"control: a certificate of the right CA for another name is refused ({err})")
    got, err = portal(wrong_name, {**p, "server-url": f"https://{OTHER}:8443".encode()}, f"{TAG}-c7")
    check(got == "snowplow_reader 42", f"control: under that name the same server is accepted, so only the name was wrong ({got}, {err})")
    got, err = portal(right, {**p, "password": b"not-the-password"}, f"{TAG}-c8")
    check(got is None and isinstance(err, RuntimeError), f"control: another password is refused ({err})")

    both = secrets(True, pem + pem2)[PORTAL]
    for box, which in ((right, "the old CA"), (second, "the new CA")):
        got, err = portal(box, {**both, "password": p["password"]}, f"{TAG}-both")
        check(got == "snowplow_reader 42", f"two certificates in the CA text: the server of {which} is accepted ({got}, {err})")

    off = secrets(False)
    for name in (PORTAL, SANDBOX):
        check(set(off[name]) == {"server-url", "username", "password"} and off[name]["server-url"].decode() == f"http://{HOST}:8123", f"switch off: {name} says http on 8123 and has no CA")
    got, err = portal(right, {**off[PORTAL], "password": p["password"]}, f"{TAG}-off")
    check(got == "snowplow_reader 42", f"switch off: the read over http works as before ({got}, {err})")
    got, err = sandbox(right, off[SANDBOX], ca / "ca.crt", f"{TAG}-off2")
    check(got is None and type(err) is ValueError, "switch off: the sandbox check with its own TLS on makes no call, so its switch and this one go together")

    ask(right, "SYSTEM FLUSH LOGS")
    rows = ask(right, f"SELECT query_id, toString(is_secure) FROM system.query_log WHERE type = 'QueryFinish' AND startsWith(query_id, '{TAG}-') ORDER BY query_id")
    want = {f"{TAG}-portal": "1", f"{TAG}-sandbox": "1", f"{TAG}-sandbox2": "1", f"{TAG}-both": "1", f"{TAG}-crlf": "1", f"{TAG}-off": "0"}
    check(dict(r.split("\t") for r in rows.splitlines()) == want, f"the server counted exactly these queries, the one of the switch off as not secure ({rows.split()})")


try:
    main()
finally:
    for b in STARTED:
        subprocess.run(["docker", "rm", "-f", "-v", b], capture_output=True)
    shutil.rmtree(WORK, ignore_errors=True)
log("RESULT: " + ("all checks passed" if not FAILS else f"{len(FAILS)} failed"))
sys.exit(1 if FAILS else 0)
