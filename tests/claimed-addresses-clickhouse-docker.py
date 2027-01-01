#!/usr/bin/env python3
"""What krateo_audit holds of krateo.request.claimed_addresses, the addresses named by a request's headers (otel-collector-daemonset 0.1.77).

tests/address-shortening-docker.py reads what the address processor writes; this reads the row in the table. A throwaway ClickHouse with the chart's own
schema, and the collector with the rendered pipeline logs/audit as it is (without k8sattributes, which needs the API server), its exporter pointed at
that server. Sent: a record with short and with long lists, with a text in the place of the list, and a refusal. Read back: LogAttributes of each row.
  1. an ordinary record holds networks and placeholders, and no address of the list is anywhere in the row;
  2. a refusal holds the list as it came;
  3. a record that is not an audit record is not in krateo_audit;
  4. COUNTER-TEST: the same pipeline without the statements of the field: every address IS in the stored row, in full.

Run: python3 tests/claimed-addresses-clickhouse-docker.py [repo-root]
Needs docker, helm. Exit 0 = all passed.
"""
import base64
import importlib.util
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import export_senders_lib as L  # noqa: E402  (the throwaway network, the ClickHouse and the cut of a rendered config)
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)

spec = importlib.util.spec_from_file_location("addrshort", pathlib.Path(__file__).resolve().parent / "address-shortening-docker.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)
check, FAILS, FIELD = A.check, A.FAILS, A.CLAIMED

LONG = [f"198.51.{100 + i}.{i + 1}" for i in range(32)]
SHORT = ["203.0.113.9:4711", "2001:db8:1::5", "10.1.2.3"]
TEXT = {"stringValue": "203.0.113.9, 198.51.100.77"}
NETS = [f"198.51.{100 + i}.0/24" for i in range(8)] + ["::/0", "198.51.131.0/24"]
#        id -> (outcome, what is sent, what the table holds)
RECORDS = {"short": ("success", SHORT, ["203.0.113.0/24", "2001:db8:1::/48", "10.1.2.3"]), "long": ("success", LONG, NETS), "text": ("success", TEXT, ["::/0"]),
           "refused": ("denied", LONG, LONG)}
PLANTED = ["203.0.113.9", "2001:db8:1::5", "198.51.100.77", *LONG]


def whole(text):
    return [n for n in PLANTED if re.search(r"(?<![0-9a-f.:])" + re.escape(n) + r"(?![0-9a-f.])", text)]


def send(rig, image, cfg, name, ch):
    """A collector with this config gets every record; the ids in the table begin with `name`."""
    work = rig.tmpdir()
    (work / "otel.yaml").write_text(ottl_text.dump(cfg))
    (work / "otel.yaml").chmod(0o644)
    col = rig.run(name, image, "--config=/cfg/otel.yaml", ports=(4318,), env=L.collector_env(ch), mounts=(f"{work}:/cfg:ro",))
    port = rig.host_port(col, 4318)

    def post(req):
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(req).encode(), headers={"content-type": "application/json"}, method="POST"), timeout=10).read()

    def up():
        try:
            post({})
        except urllib.error.HTTPError:
            pass
        return True
    L.wait_until(up, f"the collector {name}", 90)
    for tid, (outcome, value, _) in RECORDS.items():
        post(A.audit_record(f"{name}:{tid}", "gateway.mcp", outcome, None, None, claimed=value))
    plain = A.audit_record(f"{name}:plain", "gateway.mcp", "success", None, None, claimed=SHORT)
    for a in plain["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["attributes"]:
        if a["key"] == "event.name":
            a["value"] = {"stringValue": "other"}
    post(plain)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = A.render(root)
    with L.Rig("claimed") as rig:
        ch = L.ClickHouse(rig)
        ch.make_tables(root)

        def config(drop=None):
            cfg = L.reduce_config(relay, ["logs/audit"])
            pipe = cfg["service"]["pipelines"]["logs/audit"]
            check(pipe["exporters"] == ["clickhouse/audit"] and pipe["processors"][-1] == A.APROC and pipe["processors"].count("transform") == 1,
                  f"the pipeline is the rendered one: {pipe['processors']}")
            cfg["service"].pop("telemetry", None)
            for g in cfg["processors"][A.APROC]["log_statements"]:
                before = len(g["statements"])
                g["statements"] = [x for x in g["statements"] if not (drop and drop(x))]
                check(not drop or len(g["statements"]) < before, f"{before - len(g['statements'])} statements are taken out")
            return cfg
        send(rig, image, config(), "new", ch)
        send(rig, image, config(lambda st: FIELD in st or re.search(r'cache\["(?:c[0-7l][to]|clast|nclaimed)"\]', st) is not None), "without", ch)
        want = {f"{n}:{t}" for n in ("new", "without") for t in RECORDS}
        rows = {}

        def read():
            out = ch.q("SELECT base64Encode(toJSONString(map('t', LogAttributes['t'], 'v', LogAttributes['" + FIELD + "'], 'row', toJSONString(tuple(*))))) FROM default.krateo_audit")
            rows.clear()
            for line in out.splitlines():
                j = json.loads(base64.b64decode(line))
                rows[j["t"]] = j
            return want <= set(rows)
        L.wait_until(read, "the rows in krateo_audit", 120, 1)
        time.sleep(8)  # longer than a batch: a record that should not come has had its time
        read()
    check(set(rows) == want, f"krateo_audit holds the audit records and not the others ({sorted(rows)})")
    for t, (outcome, sent, stored) in RECORDS.items():
        got = json.loads(rows[f"new:{t}"]["v"])
        found = whole(rows[f"new:{t}"]["row"])
        check(got == stored and (bool(found) if outcome == "denied" else not found), f"{t} ({outcome}): the stored row holds {str(got)[:140]}; addresses in full in the row: {len(found)}")
        raw = rows[f"without:{t}"]["v"]
        full = whole(rows[f"without:{t}"]["row"])
        sent_text = sent["stringValue"] if isinstance(sent, dict) else sent
        check((raw if isinstance(sent, dict) else json.loads(raw)) == sent_text and full, f"COUNTER-TEST {t}: without the statements the stored row holds the addresses in full ({len(full)})")
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
