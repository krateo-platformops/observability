"""Keeps one public CA certificate up to date in one object of another namespace.

/source/ca.crt is the only key of the issued Secret that this pod has mounted: not the private keys. It is written, with PATCH, into the object TARGET
(the chart creates it empty), and that is all this account may do. Written again when the file changes, and every ten minutes. FIELD is stringData for a
Secret and data for a ConfigMap. /state/published exists while the last write was accepted: the readiness of the pod."""
import json
import os
import pathlib
import re
import signal
import ssl
import sys
import time
import urllib.error
import urllib.request

SOURCE, DONE = pathlib.Path("/source/ca.crt"), pathlib.Path("/state/published")
ACCOUNT = pathlib.Path("/var/run/secrets/kubernetes.io/serviceaccount")
LOOK, AGAIN = 15, 600  # seconds: between two looks at the file, and until it is written again although nothing changed


def certificates(text):
    """The certificates of `text`, and nothing else. Raises when there is none, or when something in it is no certificate."""
    block = r"-----BEGIN CERTIFICATE-----\s[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----"
    found = re.findall(block, text)
    if not found or re.sub(block, "", text).strip():
        raise ValueError("the file is not a list of certificates: nothing is published")
    return "\n".join(found) + "\n"


def publish(pem):
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    url = f"https://{'[' + host + ']' if ':' in host else host}:{os.environ['KUBERNETES_SERVICE_PORT']}{os.environ['TARGET']}"
    request = urllib.request.Request(url, json.dumps({os.environ["FIELD"]: {"ca.crt": pem}}).encode(), method="PATCH", headers={
        "Content-Type": "application/merge-patch+json", "Authorization": "Bearer " + (ACCOUNT / "token").read_text().strip()})
    tls = ssl.create_default_context(cafile=str(ACCOUNT / "ca.crt"))
    tls.verify_flags &= ~ssl.VERIFY_X509_STRICT  # chain and name are checked; not every cluster's CA has all the fields the strict mode asks for
    with urllib.request.urlopen(request, timeout=10, context=tls) as answer:
        answer.read()


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    last, when, said = None, 0.0, None
    while True:
        try:
            pem = certificates(SOURCE.read_text())
            if pem != last or time.monotonic() - when > AGAIN:
                publish(pem)
                if pem != last:
                    print("published to " + os.environ["TARGET"], flush=True)
                last, when, said = pem, time.monotonic(), None
            DONE.touch()
        except (OSError, ValueError) as e:  # HTTPError and URLError are OSErrors
            DONE.unlink(missing_ok=True)
            text = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else str(e)
            if text != said:
                print("not published: " + text, flush=True)
            last, said = None, text
        time.sleep(LOOK)


if __name__ == "__main__":
    main()
