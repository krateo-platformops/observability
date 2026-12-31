#!/usr/bin/env python3
"""The alerts also recognise reworded error messages.

Four alerts (sre-krateo-composition-reconcile-error, sre-rbac-denied-burst, sre-upstream-timeouts, sre-certificate-expiry-warning) count a fault
whether its text is worded the way it always was or the new way, and leave out an ordinary conflict in both wordings. Every text below is made up.
A case that expects silence stands beside one with another text on the same rows that the alert DOES count, so that zero rows cannot pass.

The new wording comes in three shapes: with the step, the object and `failed: ` in front (`get Widget ns/name failed: 403 Forbidden, widgets`), bare
(`403 Forbidden, widgets`), which is the whole `err` of a line a controller writes about its provider's answer, and with other words in front
(`cannot read the settings: 403 Forbidden, secrets`, 0.1.139). The words `HTTP error: 403 Forbidden`, wherever they stand: silent.
One refused pass of such a controller is two lines, its own one and controller-runtime's `Reconciler error` with the step in front:
sre-rbac-denied-burst counts the pair ONCE. Counter-tests: the where without the term that leaves the first line out counts the pair twice, the where
without the shapes in `err` and `error` counts none of the lines that have no second one, the one of 0.1.138 none of the third shape, and the one that
does not take `HTTP error: ` out counts these words.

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
    "not_tls": f"get {OBJ} failed: TLS handshake failed: the peer does not speak TLS",
    "tls_alert": f"get {OBJ} failed: TLS handshake failed: alert from the peer",
    "merge": "the patch conflicts with concurrent changes; details are not shown",
    "dns": f"get {OBJ} failed: DNS lookup failed",
    "tls_harmless": f"get {OBJ} succeeded: TLS handshake took 3 ms, the peer speaks TLS 1.3",
}

# The same texts bare: the whole `err` of the controller's own line.
BARE = {
    "forbidden": "403 Forbidden, secrets",
    "forbidden_nokind": "403 Forbidden",
    "forbidden_more": "403 Forbidden, secrets; further errors are not shown here",
    "forbidden_second": "network timeout; 403 Forbidden, secrets",
    "conflict": "409 Conflict, widgets",
    "deadline": "deadline exceeded",
    "canceled": "canceled",
    "iotimeout": "network timeout",
    "x509": "TLS certificate is not valid",
    "not_tls": "TLS handshake failed: the peer does not speak TLS",
    "tls_alert": "TLS handshake failed: alert from the peer",
}
# The same with other words than `failed: ` in front (0.1.139). Made up: no recorded line of this shape is used here.
SHORT = {
    "kind": "cannot read the settings: 403 Forbidden, secrets",
    "nokind": "cannot read the settings: 403 Forbidden",
    "more": "cannot read the settings: 403 Forbidden, secrets; further errors are not shown here",
    "two_steps": "cannot prepare the call: cannot read the settings: 403 Forbidden, secrets",
    "after_part": "network timeout; cannot read the settings: 403 Forbidden, secrets",
    "beside_web": "HTTP error: 403 Forbidden; cannot read the settings: 403 Forbidden, secrets",
}
WEB = {   # the words HTTP error: 403 Forbidden, wherever they stand: silent
    "whole": "HTTP error: 403 Forbidden",
    "kind": "HTTP error: 403 Forbidden, made-up-page",
    "behind_step": "fetch failed: HTTP error: 403 Forbidden",
    "second_part": "network timeout; HTTP error: 403 Forbidden; further errors are not shown here",
    "twice": "HTTP error: 403 Forbidden; HTTP error: 403 Forbidden",
}
# The controller's own line of a refused pass, and the words `Reconciler error` puts in front of its text.
PASS = {
    "Cannot connect to provider": "connect failed: ",
    "Cannot observe external resource": "observe failed: ",
    "Cannot create external resource": "create failed: ",
    "Cannot update external resource": "update failed: ",
    "Cannot delete external resource": "delete failed: ",
}
OWN = {   # lines about the controller's own request: the text has words in front in both lines
    "Cannot get managed resource": "cannot get managed resource: ",
    "Cannot add managed resource finalizer": "cannot determine creation result: ",
    "Cannot remove managed resource finalizer": "cannot update managed resource status: ",
    "Cannot update managed resource": "cannot update managed resource: ",
    "cannot update managed resource annotations": "cannot update managed resource annotations: ",
}


def own_line(now, k, msg, text, key="err", request=True):
    """The controller's own line. A controller on provider-runtime writes the key `request`; one that writes no `Reconciler error` has none."""
    body = {"time": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "level": "ERROR", "msg": msg, key: text}
    body.update({"request": {"Namespace": "made-up-ns", "Name": f"w{k}"}} if request else {"kind": "Widget", "namespace": "made-up-ns", "name": f"w{k}"})
    return da.log_row(now - dt.timedelta(seconds=20 + k), body, "made-up-provider")


def reconciler_line(now, k, text, key="err"):
    return da.log_row(now - dt.timedelta(seconds=20 + k), {"level": "ERROR", "msg": "Reconciler error", "controller": "widget", "controllerKind": "Widget",
                                                           "namespace": "made-up-ns", "name": f"w{k}", "reconcileID": f"r{k}", key: text}, "made-up-provider")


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

        def fires_bare(alert, key, want):
            """The bare shape as the whole `err` of the controller's own line."""
            n = max(N, thr[alert])
            db.load([own_line(now, k, "Cannot observe external resource", BARE[key]) for k in range(n)])
            got = db.count(where[alert])
            da.check(got == (n if want else 0), f"{alert}: bare form {BARE[key]!r}: {got} of {n} lines count, want {n if want else 0}")

        # 1. Reconciler error: both wordings of an error count; the excluded ones, in both forms, do not.
        for form, tag in ((OLD, "old"), (NEW, "new")):
            fires(RECONCILE, f"{tag} form, an error that is not excluded", form["other"], True, True)
            fires(RECONCILE, f"{tag} form, a refused patch", form["forbidden"], True, True)
        fires(RECONCILE, "old excluded form: the object has been modified", OLD["conflict"], False, True)
        fires(RECONCILE, "old excluded form: context canceled", OLD["canceled"], False, True)
        fires(RECONCILE, "new excluded form: 409 Conflict", NEW["conflict"], False, True)
        fires(RECONCILE, "new excluded form: canceled", NEW["canceled"], False, True)
        for key in ("conflict", "canceled"):
            fires(RECONCILE, f"new excluded form behind the step: observe failed: {BARE[key]}", "observe failed: " + BARE[key], False, True)
        for key in ("forbidden", "deadline", "x509", "tls_alert"):
            fires(RECONCILE, f"new form behind the step: observe failed: {BARE[key]}", "observe failed: " + BARE[key], True, True)
        fires(RECONCILE, "a client-side merge conflict is counted, as in the old wording", "update failed: " + NEW["merge"], True, True)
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
        fires(RBAC, "control: another program's words HTTP error: 403 Forbidden", "HTTP error: 403 Forbidden", False)
        fires(RBAC, "refused write, Forbidden (403) with a reason", MID["forbidden"], True)
        fires(RBAC, "refused write, (403) without a reason", MID["forbidden_noreason"], True)
        fires(RBAC, "refused write, Forbidden (403) behind a webhook sentence", MID["webhook"], True)
        fires(RBAC, "refused write, Conflict (409)", MID["conflict"], False)
        fires(RBAC, "control: refused write (500) without a reason", MID["server"], False)
        fires(RBAC, "control: refused write, Invalid (422)", MID["invalid"], False)
        fires(RBAC, "old form of a conflict", OLD["conflict"], False)
        fires(RBAC, "new form of a conflict", NEW["conflict"], False)
        fires(RBAC, "new form of another refusal (422 Invalid)", NEW["other"], False)

        # 2b. the bare shape, and one refusal = one count. n refused passes are exactly n, whatever their number of lines.
        n = thr[RBAC]

        def counted(label, lines, want, w=where[RBAC]):
            db.load(lines)
            got = db.count(w)
            da.check(got == want, f"{RBAC}: {label}: {len(lines)} lines count {got}, want {want}")

        def pairs(msg, lead, text, key="err"):
            return [x for k in range(n) for x in (own_line(now, k, msg, text, key), reconciler_line(now, k, lead + text, key))]

        for msg, lead in PASS.items():
            counted(f"a refused pass, '{msg}' (bare) and 'Reconciler error' ('{lead}' in front)", pairs(msg, lead, BARE["forbidden"]), n)
        counted("the same with the key error", pairs("Cannot observe external resource", "observe failed: ", BARE["forbidden"], "error"), n)
        for key in ("forbidden_nokind", "forbidden_more"):
            counted(f"a refused pass, {BARE[key]!r}", pairs("Cannot observe external resource", "observe failed: ", BARE[key]), n)
        for msg, lead in OWN.items():
            counted(f"the controller's own request refused, '{msg}' and 'Reconciler error', both with words in front", pairs(msg, lead, NEW["forbidden"]), n)
        counted("a refused finalizer of the provider (bare; 'Reconciler error' has no 'failed: ' in front of it)",
                pairs("Cannot remove managed resource finalizer", "cannot update managed resource status: ", BARE["forbidden"]), n)
        counted("'Cannot disconnect from provider' has no second line", [own_line(now, k, "Cannot disconnect from provider", BARE["forbidden"]) for k in range(n)], n)
        for key in ("forbidden", "forbidden_nokind", "forbidden_more", "forbidden_second"):
            counted(f"a controller that writes no 'Reconciler error', {BARE[key]!r}",
                    [own_line(now, k, "Cannot observe external resource", BARE[key], request=False) for k in range(n)], n)
        # 2c. other words in front (0.1.139): each shape counts, a pair counts once, the words HTTP error: 403 Forbidden do not count
        for key, text in SHORT.items():
            counted(f"other words in front, {key}, in a line with no second one ({text!r})", [own_line(now, k, "made-up step failed", text, request=False) for k in range(n)], n)
            counted(f"the same with the key error, {key}", [own_line(now, k, "made-up step failed", text, "error", request=False) for k in range(n)], n)
        for msg, lead in {**PASS, **OWN}.items():
            counted(f"a refused pass, other words in front in both lines, '{msg}' and 'Reconciler error'", pairs(msg, lead, SHORT["kind"]), n)
        for msg, lead in OWN.items():
            counted(f"a refused pass, bare in the first line and '{lead}' in front in the second, '{msg}'", pairs(msg, lead, BARE["forbidden"]), n)
        for key, text in WEB.items():
            counted(f"control: the words HTTP error: 403 Forbidden, {key} ({text!r})", [own_line(now, k, "made-up step failed", text, request=False) for k in range(n)], 0)
            counted(f"control: the words HTTP error: 403 Forbidden, {key}, in both lines of a pass", pairs("Cannot observe external resource", "observe failed: ", text), 0)
        for label, text in (("a longer sentence", "cannot read the page: 403 Forbidden by the vendor's gateway"), ("another number", "cannot read the page: 1403 Forbidden"),
                            ("no space behind the colon", "code:403 Forbidden, secrets"), ("other words directly in front", "the answer was 403 Forbidden, secrets"),
                            ("another case", "cannot read the settings: 403 forbidden, secrets"), ("a conflict", "cannot read the settings: 409 Conflict, secrets")):
            counted(f"control: other words in front, {label} ({text!r})", [own_line(now, k, "made-up step failed", text, request=False) for k in range(n)], 0)
        counted("control: other words in front, but in another field than err or error",
                [da.log_row(now - dt.timedelta(seconds=20 + k), {"level": "INFO", "msg": SHORT["kind"], "note": SHORT["kind"]}, "made-up-provider") for k in range(n)], 0)
        for label, text in (("the words HTTP error: 403 Forbidden, as the whole text", "HTTP error: 403 Forbidden"), ("a longer sentence", "403 Forbidden by the vendor's gateway"),
                            ("another number", "1403 Forbidden"), ("a conflict", BARE["conflict"]), ("a timeout", BARE["deadline"])):
            counted(f"control: {label} ({text!r})", [own_line(now, k, "Cannot observe external resource", text, request=False) for k in range(n)], 0)
        counted("control: the words in another field than err or error",
                [da.log_row(now - dt.timedelta(seconds=20 + k), {"level": "INFO", "msg": "403 Forbidden", "note": "403 Forbidden, secrets"}, "made-up-provider") for k in range(n)], 0)
        # counter-tests: one changed term of the where gives another number on the same lines
        ten = ", ".join(f"'{m}'" for m in [*PASS, *OWN])
        both = where[RBAC].replace(f" AND NOT (JSONHas(Body, 'request') AND JSONExtractString(Body, 'msg') IN ({ten}))", "")
        da.check(both != where[RBAC], f"{RBAC}: the where holds the term that leaves out the first of the two lines")
        counted("counter-test: without that term the pair counts twice (bare)", pairs("Cannot observe external resource", "observe failed: ", BARE["forbidden"]), 2 * n, both)
        counted("counter-test: without that term the pair counts twice (other words in front)", pairs("Cannot observe external resource", "observe failed: ", SHORT["kind"]), 2 * n, both)
        counted("counter-test: without that term the controller's own request counts twice", pairs("Cannot get managed resource", "cannot get managed resource: ", NEW["forbidden"]), 2 * n, both)
        shape = "(^|[:;] )403 Forbidden($|[,;])"
        nobare = where[RBAC].replace(shape, "(^|[:;] )000 Forbidden($|[,;])")
        da.check(nobare != where[RBAC], f"{RBAC}: the where holds the shapes read in err and error")
        counted("counter-test: without the bare form a line with no second one is silent",
                [own_line(now, k, "Cannot observe external resource", BARE["forbidden"], request=False) for k in range(n)], 0, nobare)
        before = where[RBAC].replace(shape, "(^|; )403 Forbidden($|[,;])")
        counted("counter-test: with the pattern of 0.1.138 other words in front are not seen",
                [own_line(now, k, "made-up step failed", SHORT["kind"], request=False) for k in range(n)], 0, before)
        web = where[RBAC].replace("replaceAll(e, 'HTTP error: 403 Forbidden', 'HTTP error')", "e")
        da.check(web != where[RBAC], f"{RBAC}: the where takes the words HTTP error: 403 Forbidden out of the text")
        counted("counter-test: without that the words HTTP error: 403 Forbidden count", [own_line(now, k, "made-up step failed", WEB["whole"], request=False) for k in range(n)], n, web)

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

        for key, want in (("deadline", True), ("iotimeout", True), ("canceled", False), ("forbidden", False), ("conflict", False), ("x509", False), ("tls_alert", False)):
            fires_bare(TIMEOUTS, key, want)

        # 4. the certificate rule: the old x509 text, and the new certificate wordings
        fires(CERT, "old form: x509: certificate", OLD["x509"], True)
        fires(CERT, "new form: TLS certificate is not valid", NEW["x509"], True)
        fires(CERT, "new form: TLS certificate signed by an unknown authority", NEW["unknown_authority"], True)
        fires(CERT, "new form: TLS certificate does not match the host name", NEW["wrong_host"], True)
        fires(CERT, "new form: TLS certificate verification failed", NEW["verify_failed"], True)
        fires(CERT, "new form: the peer does not speak TLS", NEW["not_tls"], True)
        for key, want in (("x509", True), ("not_tls", True), ("tls_alert", False), ("iotimeout", False), ("forbidden", False), ("conflict", False)):
            fires_bare(CERT, key, want)
        fires(CERT, "control: an alert from the peer is not a statement about a certificate", NEW["tls_alert"], False)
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
