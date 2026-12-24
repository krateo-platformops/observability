#!/usr/bin/env python3
"""The alerts also recognise reworded error messages.

Four alerts (sre-krateo-composition-reconcile-error, sre-rbac-denied-burst, sre-upstream-timeouts, sre-certificate-expiry-warning) count a fault
whether its text is worded the way it always was or the new way, and leave out an ordinary conflict in both wordings. Every text below is made up.
Each case that expects silence first shows, on the same rows, that the alert DOES count with another text, so that zero rows cannot pass.

Run: python3 tests/error-text-forms-docker.py [repo-root]       (needs Docker, like definition-alerts-docker.py)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

RECONCILE = "sre-krateo-composition-reconcile-error"
RBAC = "sre-rbac-denied-burst"
TIMEOUTS = "sre-upstream-timeouts"
CERT = "sre-certificate-expiry-warning"
N = 5            # lines per case, or the alert's own threshold where that is higher (20 and 50 in the extended tier)

OBJ = "Widget made-up-ns/made-up-name"
OLD = {
    "conflict": 'Operation cannot be fulfilled on widgets.example.invalid "made-up-name": the object has been modified; please apply your changes to the latest version and try again',
    "canceled": "Get \"https://made-up-host/api\": context canceled",
    "forbidden": 'widgets.example.invalid is forbidden: User "system:serviceaccount:made-up-ns:made-up-sa" cannot get resource "widgets" in API group "example.invalid" in the namespace "made-up-ns"',
    "deadline": 'Get "https://made-up-host/api": context deadline exceeded',
    "iotimeout": 'dial tcp 10.0.0.1:443: i/o timeout',
    "refused": 'dial tcp 10.0.0.1:443: connect: connection refused',
    "other": "the chart could not be rendered",
    "x509": "Get \"https://made-up-host/api\": x509: certificate has expired or is not yet valid",
}
# core-provider's own wording for a refused write: with the reason, and without it when the server gave none
MID = {
    "conflict": 'update of Secret "made-up-ns/made-up-name" was refused: Conflict (409); details withheld, the object is a Secret',
    "conflict_noreason": 'update of Secret "made-up-ns/made-up-name" was refused (409); details withheld, the object is a Secret',
    "forbidden": 'get of Secret "made-up-ns/made-up-name" was refused: Forbidden (403); details withheld, the object is a Secret',
    "forbidden_noreason": 'get of Secret "made-up-ns/made-up-name" was refused (403); details withheld, the object is a Secret',
    "webhook": 'admission webhook "made-up.example.invalid" denied the request: update of ConfigMap "made-up-ns/made-up-name" was refused: Forbidden (403); details withheld, the object is a ConfigMap',
    "invalid": 'create of ConfigMap "made-up-ns/made-up-name" was refused: Invalid (422); details withheld, the object is a ConfigMap',
    "server": 'patch of Secret "made-up-ns/made-up-name" was refused (500); details withheld, the object is a Secret',
    "server_reason": 'patch of Secret "made-up-ns/made-up-name" was refused: InternalError (500); details withheld, the object is a Secret',
}
NEW = {
    "conflict": f"update {OBJ} failed: 409 Conflict, widgets",
    "canceled": f"get {OBJ} failed: canceled",
    "forbidden": f"get {OBJ} failed: 403 Forbidden, widgets",
    "deadline": f"get {OBJ} failed: deadline exceeded",
    "iotimeout": f"get {OBJ} failed: network timeout",
    "refused": f"get {OBJ} failed: connection refused",
    "other": f"get {OBJ} failed: 422 Invalid, widgets",
    "x509": f"get {OBJ} failed: TLS certificate is not valid",
    "unknown_authority": f"get {OBJ} failed: TLS certificate signed by an unknown authority",
    "wrong_host": f"get {OBJ} failed: TLS certificate does not match the host name",
    "verify_failed": f"get {OBJ} failed: TLS certificate verification failed",
    "not_tls": f"get {OBJ} failed: the peer does not speak TLS",
    "dns": f"get {OBJ} failed: DNS lookup failed",
    "tls_harmless": f"get {OBJ} succeeded: TLS handshake took 3 ms, the peer speaks TLS 1.3",
}


def rows(now, text, n=N, service="made-up-operator", reconciler=False):
    out = []
    for k in range(n):
        ts = now - dt.timedelta(seconds=20 + k)
        body = {"level": "ERROR", "msg": "Reconciler error" if reconciler else "call failed", "controllerKind": "Widget",
                "namespace": "made-up-ns", "name": f"w{k}", "error": text}
        out.append(da.log_row(ts, body, service))
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root, "--set", "defaultAlerts.extended=true")   # two of the four alerts are in the extended tier
    names = (RECONCILE, RBAC, TIMEOUTS, CERT)
    for name in names:
        da.check(name in alerts, f"{name} renders")
    if not all(n in alerts for n in names):
        sys.exit(1)
    where = {n: alerts[n]["where"] for n in names}
    thr = {n: max(1, int(alerts[n]["threshold"])) for n in where}
    with da.DB(root) as db:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

        def fires(alert, label, text, want, reconciler=False):
            """As many lines as the alert's threshold: every one counts (it fires), or NONE does. A number in between fails either way, so a
            case that expects silence cannot pass by being too few lines."""
            n = max(N, thr[alert])
            db.load(rows(now, text, n=n, reconciler=reconciler))
            got = db.count(where[alert])
            da.check(got == (n if want else 0), f"{alert}: {label}: {got} of {n} lines count (threshold {thr[alert]}), want {n if want else 0}")

        # 1. Reconciler error: both wordings of an error count; the excluded ones, in both forms, do not.
        for form, tag in ((OLD, "old"), (NEW, "new")):
            fires(RECONCILE, f"{tag} form, an error that is not excluded", form["other"], True, True)
            fires(RECONCILE, f"{tag} form, a refused patch", form["forbidden"], True, True)
        fires(RECONCILE, "old excluded form: the object has been modified", OLD["conflict"], False, True)
        fires(RECONCILE, "old excluded form: context canceled", OLD["canceled"], False, True)
        fires(RECONCILE, "new excluded form: 409 Conflict", NEW["conflict"], False, True)
        fires(RECONCILE, "new excluded form: canceled", NEW["canceled"], False, True)
        # a text that merely holds the word is not the class
        fires(RECONCILE, "control: 'canceled' inside a longer word is counted", "the subscription was canceledX by the vendor", True, True)
        fires(RECONCILE, "control: 409 AlreadyExists is not a Conflict", f"create {OBJ} failed: 409 AlreadyExists, widgets", True, True)

        # core-provider's wording of a refused write: a conflict is not an error, any other refusal is
        fires(RECONCILE, "refused write, Conflict (409) with a reason", MID["conflict"], False, True)
        fires(RECONCILE, "refused write, (409) without a reason", MID["conflict_noreason"], False, True)
        fires(RECONCILE, "refused write, Forbidden (403) counts", MID["forbidden"], True, True)
        fires(RECONCILE, "refused write, Invalid (422) counts", MID["invalid"], True, True)
        fires(RECONCILE, "control: refused write (500) without a reason counts as an error", MID["server"], True, True)
        fires(RECONCILE, "control: refused write InternalError (500) counts as an error", MID["server_reason"], True, True)
        # 2. is forbidden: user
        fires(RBAC, "old form: is forbidden: User", OLD["forbidden"], True)
        fires(RBAC, "new form: 403 Forbidden", NEW["forbidden"], True)
        fires(RBAC, "control: another program's refused web request (HTTP error: 403 Forbidden)", "HTTP error: 403 Forbidden", False)
        fires(RBAC, "refused write, Forbidden (403) with a reason", MID["forbidden"], True)
        fires(RBAC, "refused write, (403) without a reason", MID["forbidden_noreason"], True)
        fires(RBAC, "refused write, Forbidden (403) behind a webhook sentence", MID["webhook"], True)
        fires(RBAC, "refused write, Conflict (409)", MID["conflict"], False)
        fires(RBAC, "control: refused write (500) without a reason", MID["server"], False)
        fires(RBAC, "control: refused write, Invalid (422)", MID["invalid"], False)
        fires(RBAC, "old form of a conflict", OLD["conflict"], False)
        fires(RBAC, "new form of a conflict", NEW["conflict"], False)
        fires(RBAC, "new form of another refusal (422 Invalid)", NEW["other"], False)

        # 3. context deadline exceeded / connection refused
        for key in ("deadline", "iotimeout", "refused"):
            fires(TIMEOUTS, f"old form: {key}", OLD[key], True)
            fires(TIMEOUTS, f"new form: {key}", NEW[key], True)
        fires(TIMEOUTS, "new form: DNS lookup failed", NEW["dns"], True)
        fires(TIMEOUTS, "control: a harmless line with TLS in it", NEW["tls_harmless"], False)
        fires(TIMEOUTS, "control: a certificate problem is not a timeout", NEW["not_tls"], False)
        fires(TIMEOUTS, "old form of a conflict", OLD["conflict"], False)
        fires(TIMEOUTS, "new form of a conflict", NEW["conflict"], False)
        fires(TIMEOUTS, "new form of another refusal (422 Invalid)", NEW["other"], False)

        # 4. the certificate rule: the old x509 text, and the new certificate wordings
        fires(CERT, "old form: x509: certificate", OLD["x509"], True)
        fires(CERT, "new form: TLS certificate is not valid", NEW["x509"], True)
        fires(CERT, "new form: TLS certificate signed by an unknown authority", NEW["unknown_authority"], True)
        fires(CERT, "new form: TLS certificate does not match the host name", NEW["wrong_host"], True)
        fires(CERT, "new form: TLS certificate verification failed", NEW["verify_failed"], True)
        fires(CERT, "new form: the peer does not speak TLS", NEW["not_tls"], True)
        fires(CERT, "control: a harmless line with TLS in it", NEW["tls_harmless"], False)
        fires(CERT, "control: DNS lookup failed is not a certificate", NEW["dns"], False)
        fires(CERT, "control: the peer-does-not-speak-TLS words in running prose", "the notes say the peer does not speak TLS here", False)
        fires(CERT, "new form of a conflict", NEW["conflict"], False)
        fires(CERT, "new form of a refusal", NEW["forbidden"], False)
        fires(CERT, "control: the words in running prose are not the class", "the TLS certificate is not valid for made-up-host, says the notes", False)

        # the alerts still leave out the platform's own services, as before
        db.load(rows(now, NEW["forbidden"], service="krateo-alert-provider") + rows(now, NEW["deadline"], service="krateo-alert-provider"))
        da.check(db.count(where[RBAC]) == 0 and db.count(where[TIMEOUTS]) == 0, "a line of krateo-alert-provider counts in neither alert")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
