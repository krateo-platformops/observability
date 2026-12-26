#!/usr/bin/env python3
"""A stand-in for showback's POST /v1/usage, for tests/llm-usage-writer-docker.py and tests/llm-usage-writer-catchup-docker.py. Standard library only: it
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
  - more scenario keys, for /v1/usage only (tests/llm-usage-writer-catchup-docker.py):
      "always": N              every request answers N (a disturbance with no end; the token rule comes first);
      "max_bytes": N           a longer body is a 400 "http: request body too large", as showback answers above its own limit;
      "refuse_tenants": [..]   a request that holds a record of one of these tenants is a 400 as a whole, and nothing of it is stored;
      "before": T, "before_status": N   a request that holds a record whose windowStart is before T answers N;
      "delay": S               every request is answered after S seconds;
      "hang_at": N             the N-th request of the scenario gets no answer for "hang_seconds" and stores nothing;
  - /state/requests.jsonl: one line per POST, with the raw body.
GET /v1/usage/sum?tenant=&metric=&source=&from=&to= answers as showback 0.13.3 does: the records of the ledger whose window starts in [from, to), each id once,
over every org (org is no parameter); 400 for an unknown parameter, one given twice, a missing one or a bad range; 401 without the token; 403 for a metric the
account may not read; 409 when the records have two units; nothing there is a 200 with quantity 0, records 0 and an empty unit. Its requests go to
/state/sums.jsonl (path, tenant, metric, status). Scenario keys:
      "readable": [..]     the metrics of the account's reader entry (default: both the writer sends; [] = no entry);
      "sum_status": N      every sum answers N, or only those of the tenants in "sum_tenants";
      "sum_body": TEXT     the same with a 200 and this text;
      "sum_factor": F      the quantity is multiplied by F (a sum made in another order differs in its last digits).
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOK, STATE = "/tok/token", "/state"
FIELDS = {"recordId", "org", "tenant", "blueprint", "resourceId", "metric", "quantity", "unit", "windowStart", "windowEnd",
          "tags", "source", "class"}
N = [0]
OBSERVED = {}   # (feed, tenant, metric, window_start) -> row
HEARTBEATS = {}  # (feed, tenant) -> heartbeat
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
        if self.path.startswith("/v1/usage/sum"):
            return self.usage_sum()
        self.reply(200 if self.path == "/healthz" else 404, {})

    def usage_sum(self):
        sc = scenario()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True)
        tenant, metric = q.get("tenant", [""])[0], q.get("metric", [""])[0]
        want = current_token()
        when = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
        text = None
        if not want or self.headers.get("Authorization", "") != f"Bearer {want}":
            code, out = 401, {"error": "invalid token"}
        elif metric not in sc.get("readable", ["llm_cost_usd", "llm_live_session_seconds"]):
            code, out = 403, {"error": "not a reader"}
        elif (set(q) - {"tenant", "metric", "source", "from", "to"} or any(len(v) != 1 or len(v[0]) > 256 for v in q.values())
              or not tenant or not metric or not all(re.fullmatch(when, q.get(k, [""])[0]) for k in ("from", "to")) or q["from"][0] >= q["to"][0]):
            code, out = 400, {"error": "bad query"}
        elif (sc.get("sum_status") or sc.get("sum_body") is not None) and tenant in sc.get("sum_tenants", [tenant]):
            code, out, text = sc.get("sum_status", 200), {"error": "scripted"}, sc.get("sum_body")
        else:
            src = q.get("source", [""])[0]
            recs = [r for r in list(LEDGER.values()) if r["tenant"] == tenant and r["metric"] == metric and (not src or r.get("source") == src)
                    and q["from"][0] <= r["windowStart"] < q["to"][0]]
            units = sorted({r.get("unit", "") for r in recs})
            if len(units) > 1:
                code, out = 409, {"error": "different units"}
            else:
                total = sum(r["quantity"] for r in reversed(recs)) * sc.get("sum_factor", 1)
                code, out = 200, {"tenant": tenant, "metric": metric, "source": src, "from": q["from"][0], "to": q["to"][0], "quantity": total,
                                  "unit": units[0] if units else "", "records": len(recs)}
        with open(f"{STATE}/sums.jsonl", "a") as f:
            f.write(json.dumps({"path": self.path, "tenant": tenant, "metric": metric, "status": code}) + "\n")
        if text is None:
            return self.reply(code, out)
        self.send_response(code)
        self.send_header("Content-Length", str(len(text.encode())))
        self.end_headers()
        self.wfile.write(text.encode())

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
        if self.path == "/v1/usage" and (sc.get("delay") or sc.get("hang_at")):
            try:
                with open(f"{STATE}/requests.jsonl") as f:
                    before = sum(1 for _ in f)
            except OSError:
                before = 0
            if sc.get("hang_at") == before + 1:
                time.sleep(sc.get("hang_seconds", 60))
                self.close_connection = True
                return None
            time.sleep(sc.get("delay", 0))
        if self.path not in ("/v1/usage", "/v1/observed", "/v1/heartbeat"):
            code, out = 404, {"error": "not found"}
        elif auth != f"Bearer {want}" or not want:
            code, out = 401, {"error": "invalid token"}
        elif statuses:
            code = statuses.pop(0)
            sc["statuses"] = statuses
            save(sc)
            out = {"error": f"scripted {code}"}
        elif self.path == "/v1/usage" and sc.get("always"):
            code = sc["always"]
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
        return 202, {}

    def ingest(self, raw, validate):
        sc = scenario()
        if sc.get("max_bytes") and len(raw.encode()) > sc["max_bytes"]:
            return 400, {"error": "http: request body too large"}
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
            if r.get("tenant") in sc.get("refuse_tenants", ()):
                return 400, {"error": f"record {i}: tenant {r['tenant']} is not accepted"}
        if sc.get("before") and any(r.get("windowStart", "") < sc["before"] for r in recs):
            return sc.get("before_status", 503), {"error": "scripted for older windows"}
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
