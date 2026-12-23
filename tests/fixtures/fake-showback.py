#!/usr/bin/env python3
"""A stand-in for showback's POST /v1/usage, for tests/llm-usage-writer-docker.py. Standard library only: it
runs in a bare python image.

What it copies from krateo-platformops/showback (0.3.0, 778a4385, internal/handlers/handlers.go and
internal/store/types.go; the record id as showback >= 0.4.0 derives it, which includes the source):
  - the body is one JSON object or an array of them, and a field showback's UsageRecord does not declare is a 400;
  - Authorization: Bearer <token> is required (401), and the token must be the one in /tok/token at that moment,
    so a client that kept an old token is refused the way a real TokenReview would refuse an expired one;
  - with "validate" on, UsageRecord.Validate: org, tenant, blueprint and metric are required, windowEnd must be after
    windowStart, quantity must be >= 0. (An empty blueprint is refused, so the record sends `_gateway`.)
  - an optional "class" on a usage record (the llm-usage-writer sends "live" on llm_live_session_seconds records only); it is
    kept in the stored record and is not part of the id;
  - a ledger (GET /ledger): every accepted record is stored under its derived id, so a window sent again replaces its record.
Also, for the observed feed and heartbeats (krateo-llm-usage-writer observed.enabled):
  - POST /v1/observed {"rows": [{feed, tenant, metric, window_start, window_end, quantity, unit}]}: same token rule, same
    scripted statuses; an unknown field or a missing one is a 400. The rows are kept under (feed, tenant, metric,
    window_start), so a window sent again replaces its row (GET /observed);
  - POST /v1/heartbeat {feed, tenant, observed_at, status, detail?}: same rules; the last heartbeat of each (feed, tenant) is
    kept (GET /heartbeats);
  - GET /api/v1/namespaces?labelSelector=k=v: a stand-in for the Kubernetes API's namespace list, compact JSON, filtered by
    one equality selector. It needs `Authorization: Bearer <content of /ktok/token>` (a token other than showback's). The
    namespaces come from /state/scenario.json {"namespaces": [{"name": ..., "labels": {...}}], "namespaces_status": 500}.
What it adds for the test:
  - /state/scenario.json {"statuses": [...], "validate": bool, "rotate": bool}: the next requests answer these
    statuses in order (202 once the list is empty); with "rotate" the token file is replaced after every request
    that was authorized, the way the kubelet rewrites a projected token;
  - /state/requests.jsonl: one line per request, with the raw body.
For the catch-up and the ledger check (krateo-llm-usage-writer catchUp, ledgerCheck):
  - GET /v1/feeds?tenant=<t>: {"items": [{feed, tenant, status, lastObservedAt}]} from the heartbeats; lastObservedAt moves only on a
    heartbeat with status ok, as showback's feed state does (null until then). No credential, like showback's tenant read. The
    scenario's "feeds_status" answers that status instead (a scripted failure), "feeds_garbage" answers 200 with a body that is not
    JSON, and "feeds_last_observed" replaces lastObservedAt. The status is that of the NEWEST heartbeat (it may be `unreachable`) while
    lastObservedAt is the last good time, as showback answers; POST /v1/observed refuses more than 20000 rows (400), as showback does;
  - GET /v1/usage/sum?tenant&metric&from&to[&source]: the sum of the ledger's records with that tenant and metric whose windowStart
    is in [from, to) (and that source when given), {"quantity", "records", ...}. Needs the bearer token (401) like showback; the
    scenario's "sum_status" (for example 403, a caller that is not a reader) answers that status instead.
"""
import hashlib
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOK, STATE = "/tok/token", "/state"
FIELDS = {"recordId", "org", "tenant", "blueprint", "resourceId", "metric", "quantity", "unit", "windowStart", "windowEnd",
          "tags", "source", "class"}
N = [0]
OBSERVED = {}   # (feed, tenant, metric, window_start) -> row
HEARTBEATS = {}  # (feed, tenant) -> heartbeat
LAST_OK = {}  # (feed, tenant) -> observed_at of the newest heartbeat with status ok (showback's feed_state.last_observed_at)
OBS_FIELDS = {"feed", "tenant", "metric", "window_start", "window_end", "quantity", "unit"}
HB_STATUSES = ("ok", "unreachable", "unauthorized", "forbidden_kind", "no_credential", "never_observed")  # exactly showback's; anything else is a 400
HB_FIELDS ={"feed", "tenant", "observed_at", "status", "detail"}
KTOK = "/ktok/token"
LEDGER = {}  # id -> record: a record with an id already there REPLACES it (showback's ReplacingMergeTree)


def record_id(r):
    """showback >= 0.4.0: sha256 over (source, org, tenant, blueprint, resourceId, metric, windowStart), NUL-separated."""
    h = hashlib.sha256()
    for p in (r.get("source") or "adapter", r.get("org", ""), r.get("tenant", ""), r.get("blueprint", ""), r.get("resourceId", ""),
              r.get("metric", ""), r.get("windowStart", "")):
        h.update(p.encode())
        h.update(b"\0")
    return h.hexdigest()[:32]


def scenario():
    try:
        with open(f"{STATE}/scenario.json") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(sc):
    tmp = f"{STATE}/scenario.json.tmp"
    with open(tmp, "w") as f:
        json.dump(sc, f)
    os.replace(tmp, f"{STATE}/scenario.json")


def current_token():
    try:
        with open(TOK) as f:
            return f.read().strip()
    except OSError:
        return ""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def reply(self, code, obj):
        b = json.dumps(obj, separators=(",", ":")).encode()  # compact, as the Kubernetes API server writes it
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == "/ledger":
            return self.reply(200, LEDGER)
        if self.path == "/observed":
            return self.reply(200, [dict(zip(("feed", "tenant", "metric", "window_start"), k)) | {"row": v} for k, v in OBSERVED.items()])
        if self.path == "/heartbeats":
            return self.reply(200, [v for _, v in sorted(HEARTBEATS.items())])
        if self.path.startswith("/api/v1/namespaces"):
            return self.namespaces()
        if self.path.startswith("/v1/feeds"):
            return self.feeds()
        if self.path.startswith("/v1/usage/sum"):
            return self.usage_sum()
        self.reply(200 if self.path == "/healthz" else 404, {})

    def log_get(self, code):
        with open(f"{STATE}/requests.jsonl", "a") as f:
            f.write(json.dumps({"n": 0, "method": "GET", "path": self.path, "authorization": self.headers.get("Authorization", ""), "status": code, "body": ""}) + "\n")

    def feeds(self):
        sc = scenario()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        tenant = q.get("tenant", [""])[0]
        if sc.get("feeds_garbage"):   # a 200 whose body is not JSON
            self.log_get(200)
            raw = b"this is not json"
            self.send_response(200); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
            return
        if sc.get("feeds_status"):
            self.log_get(sc["feeds_status"])
            return self.reply(sc["feeds_status"], {"error": "scripted"})
        items = []
        for (feed, t), hb in sorted(HEARTBEATS.items()):
            if tenant and t != tenant:
                continue
            last = sc.get("feeds_last_observed") or LAST_OK.get((feed, t))
            items.append({"feed": feed, "tenant": t, "status": hb["status"], "lastObservedAt": last})
        self.log_get(200)
        self.reply(200, {"items": items})

    def usage_sum(self):
        sc = scenario()
        want = current_token()
        auth = self.headers.get("Authorization", "")
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if not want or auth != f"Bearer {want}":
            code, out = 401, {"error": "invalid token"}
        elif sc.get("sum_status"):
            code, out = sc["sum_status"], {"error": "scripted"}
        else:
            g = lambda k: q.get(k, [""])[0]
            tot, n = 0.0, 0
            for r in LEDGER.values():
                if r.get("tenant") != g("tenant") or r.get("metric") != g("metric"):
                    continue
                if g("source") and (r.get("source") or "adapter") != g("source"):
                    continue
                if not (g("from") <= r.get("windowStart", "") < g("to")):
                    continue
                tot, n = tot + r["quantity"], n + 1
            code, out = 200, {"tenant": g("tenant"), "metric": g("metric"), "source": g("source"), "from": g("from"), "to": g("to"),
                              "quantity": tot, "unit": "USD", "records": n}
        self.log_get(code)
        self.reply(code, out)

    def namespaces(self):
        sc = scenario()
        auth = self.headers.get("Authorization", "")
        try:
            with open(KTOK) as f:
                want = f.read().strip()
        except OSError:
            want = ""
        entry = {"n": 0, "method": "GET", "path": self.path, "authorization": auth, "body": ""}
        if not want or auth != f"Bearer {want}":
            code, out = 401, {"error": "invalid token"}
        elif sc.get("namespaces_status"):
            code, out = sc["namespaces_status"], {"error": "scripted"}
        else:
            sel = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("labelSelector", [""])[0]
            k, _, v = sel.partition("=")
            items = [{"metadata": {"name": n["name"], "labels": n.get("labels", {}),
                                   "annotations": {"note": json.dumps({"labels": {"krateo.io/tenant-user": "decoy"}})}}}
                     for n in sc.get("namespaces", []) if not sel or n.get("labels", {}).get(k) == v]
            code, out = 200, {"kind": "PartialObjectMetadataList", "apiVersion": "meta.k8s.io/v1", "items": items}
        entry["status"] = code
        with open(f"{STATE}/requests.jsonl", "a") as f:
            f.write(json.dumps(entry) + "\n")
        self.reply(code, out)

    def do_POST(self):
        N[0] += 1
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        auth = self.headers.get("Authorization", "")
        want = current_token()
        sc = scenario()
        entry = {"n": N[0], "method": "POST", "path": self.path, "authorization": auth,
                 "content_type": self.headers.get("Content-Type", ""), "token_at_request": want, "body": raw}
        code, out = 202, {}
        statuses = sc.get("statuses") or []
        if self.path not in ("/v1/usage", "/v1/observed", "/v1/heartbeat"):
            code, out = 404, {"error": "not found"}
        elif auth != f"Bearer {want}" or not want:
            code, out = 401, {"error": "invalid token"}
        elif statuses:
            code = statuses.pop(0)
            sc["statuses"] = statuses
            save(sc)
            out = {"error": f"scripted {code}"}
        else:
            code, out = {"/v1/usage": self.ingest, "/v1/observed": self.ingest_observed,
                         "/v1/heartbeat": self.ingest_heartbeat}[self.path](raw, bool(sc.get("validate")))
        entry["status"] = code
        with open(f"{STATE}/requests.jsonl", "a") as f:
            f.write(json.dumps(entry) + "\n")
        if sc.get("rotate") and auth == f"Bearer {want}":
            nxt = f"tok-{N[0] + 1}"
            tmp = f"{os.path.dirname(TOK)}/.token.tmp"
            with open(tmp, "w") as f:
                f.write(nxt + "\n")
            os.replace(tmp, TOK)
        self.reply(code, out)

    def ingest_observed(self, raw, validate):
        try:
            body = json.loads(raw)
        except ValueError as e:
            return 400, {"error": str(e)}
        if not isinstance(body, dict) or set(body) != {"rows"} or not isinstance(body["rows"], list) or not body["rows"]:
            return 400, {"error": "want {\"rows\": [..]}"}
        if len(body["rows"]) > 20000:   # showback's maxBatch
            return 400, {"error": "more than 20000 rows in one request"}
        for i, r in enumerate(body["rows"]):
            if not isinstance(r, dict) or set(r) != OBS_FIELDS:
                return 400, {"error": f"row {i}: fields must be exactly {sorted(OBS_FIELDS)}"}
            if not isinstance(r["quantity"], (int, float)) or r["quantity"] < 0 or not r["tenant"] or r["window_end"] <= r["window_start"]:
                return 400, {"error": f"row {i}: invalid"}
        for r in body["rows"]:
            OBSERVED[(r["feed"], r["tenant"], r["metric"], r["window_start"])] = r
        return 202, {"ingested": len(body["rows"])}

    def ingest_heartbeat(self, raw, validate):
        try:
            r = json.loads(raw)
        except ValueError as e:
            return 400, {"error": str(e)}
        if not isinstance(r, dict) or not {"feed", "tenant", "observed_at", "status"} <= set(r) or not set(r) <= HB_FIELDS:
            return 400, {"error": "heartbeat fields: feed, tenant, observed_at, status, detail?"}
        if not r["tenant"] or r["status"] not in HB_STATUSES:
            return 400, {"error": f"invalid heartbeat status {r['status']!r}"}
        HEARTBEATS[(r["feed"], r["tenant"])] = r
        if r["status"] == "ok" and r["observed_at"] > (LAST_OK.get((r["feed"], r["tenant"])) or ""):
            LAST_OK[(r["feed"], r["tenant"])] = r["observed_at"]
        return 202, {}

    def ingest(self, raw, validate):
        try:
            body = json.loads(raw)
        except ValueError as e:
            return 400, {"error": str(e)}
        recs = body if isinstance(body, list) else [body]
        if not recs:
            return 400, {"error": "empty payload"}
        for i, r in enumerate(recs):
            if not isinstance(r, dict):
                return 400, {"error": f"record {i}: not an object"}
            for k in r:
                if k not in FIELDS:
                    return 400, {"error": f'json: unknown field "{k}"'}
            if validate:
                for k in ("org", "tenant", "blueprint", "metric"):
                    if not r.get(k):
                        return 400, {"error": f"record {i}: {k} is required"}
                if not (r.get("windowStart") and r.get("windowEnd") and r["windowEnd"] > r["windowStart"]):
                    return 400, {"error": f"record {i}: windowEnd must be after windowStart"}
                if not isinstance(r.get("quantity"), (int, float)) or r["quantity"] < 0:
                    return 400, {"error": f"record {i}: quantity must be >= 0"}
        for r in recs:
            LEDGER[r.get("recordId") or record_id(r)] = r
        return 202, {"ingested": len(recs)}


if __name__ == "__main__":
    # With a directory as the second argument, the Kubernetes API stand-in is also served over HTTPS (the same handler): 8443 with
    # <dir>/good.crt and 8444 with <dir>/bad.crt (a certificate from another CA), both with the key <dir>/srv.key. The test makes
    # its own CA at run time.
    if len(sys.argv) > 2:
        import ssl
        import threading
        for port, crt in ((8443, "good.crt"), (8444, "bad.crt")):
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(f"{sys.argv[2]}/{crt}", f"{sys.argv[2]}/srv.key")
            srv = ThreadingHTTPServer(("0.0.0.0", port), H)
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8080), H).serve_forever()
