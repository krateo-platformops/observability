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
  - a ledger (GET /ledger): every accepted record is stored under its derived id, so a window sent again replaces its record.
What it adds for the test:
  - /state/scenario.json {"statuses": [...], "validate": bool, "rotate": bool}: the next requests answer these
    statuses in order (202 once the list is empty); with "rotate" the token file is replaced after every request
    that was authorized, the way the kubelet rewrites a projected token;
  - /state/requests.jsonl: one line per request, with the raw body.
"""
import hashlib
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOK, STATE = "/tok/token", "/state"
FIELDS = {"recordId", "org", "tenant", "blueprint", "resourceId", "metric", "quantity", "unit", "windowStart", "windowEnd",
          "tags", "source"}
N = [0]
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
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == "/ledger":
            return self.reply(200, LEDGER)
        self.reply(200 if self.path == "/healthz" else 404, {})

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
        if self.path != "/v1/usage":
            code, out = 404, {"error": "not found"}
        elif auth != f"Bearer {want}" or not want:
            code, out = 401, {"error": "invalid token"}
        elif statuses:
            code = statuses.pop(0)
            sc["statuses"] = statuses
            save(sc)
            out = {"error": f"scripted {code}"}
        else:
            code, out = self.ingest(raw, bool(sc.get("validate")))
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
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8080), H).serve_forever()
