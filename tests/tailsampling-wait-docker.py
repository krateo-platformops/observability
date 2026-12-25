#!/usr/bin/env python3
"""When the tail sampler decides: the chart's real decision_wait (120s) and
decision_wait_after_root_received (30s), against the pinned image. Takes about 90 seconds.

The defect (0.1.20): decision_wait was 30s, and a core-provider reconcile of a deleting
CompositionDefinition lasts ~35s. Its root `reconcile` span carries provider_runtime.acted=true
(the provider-acted rule) and ends last, after the decision on the early spans, so the rule missed
and the trace was dropped. Slot = min(first span + decision_wait, root arrival + after_root)
(contrib v0.158.0 processor.go:1000-1001, idbatcher/id_batcher.go:103-128).

Two collectors take the same sends. A runs the chart as rendered. B (the control) runs 30s and no
root acceleration, the old setting, so each case can fail:
  (a) a trace whose acted root ends 35s after its first span: kept whole on A, dropped on B
  (b) a short acted trace: exported ~30s after its root arrives on A, not 120s
  (c) the control: (a) on B is dropped (5% sampling lets a few through: binomial(20, 0.05), P(9 or more) = 2e-7, so at most 8 of 20)
  (d) a child ending 20s after the root (and 45s after the first span): kept on A, dropped on B
Run: python3 tests/tailsampling-wait-docker.py [repo-root]. Exit 0 = all held.
"""
import copy
import importlib.util
import os
import pathlib
import random
import subprocess
import sys
import tempfile
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

HERE = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("ts", HERE / "tailsampling-docker.py")
ts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ts)

N = 20


def config(relay, control):
    """The chart's processors untouched, including its real waits (the shared test_config shortens
    them to 3s, so they are put back). The control gets the old wait."""
    rendered = dict(relay["processors"]["tail_sampling"])
    assert rendered["decision_wait"] == "120s", rendered["decision_wait"]
    assert rendered["decision_wait_after_root_received"] == "30s", rendered
    relay = ts.test_config(relay)
    tsp = relay["processors"]["tail_sampling"]
    tsp["decision_wait"] = rendered["decision_wait"]
    tsp["decision_wait_after_root_received"] = rendered["decision_wait_after_root_received"]
    if control:
        tsp["decision_wait"] = "30s"
        tsp.pop("decision_wait_after_root_received")
    return relay


def start(image, relay, tag):
    work = pathlib.Path(tempfile.mkdtemp(prefix=f"tswait-{tag}-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "relay.yaml").write_text(yaml.safe_dump(relay))
    os.chmod(work / "relay.yaml", 0o644)
    port = ts.free_port()
    name = f"tswait-{tag}-{port}"
    subprocess.run(
        ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-e", "MY_POD_IP=0.0.0.0",
         "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image, "--config=/cfg/relay.yaml"],
        check=True, capture_output=True,
    )
    for _ in range(60):
        try:
            ts.post(port, [])
            return name, port, work
        except Exception:
            time.sleep(1)
    logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
    raise SystemExit("FAIL collector never accepted OTLP/HTTP:\n" + (logs.stdout + logs.stderr)[-2000:])


def sid():
    return "%016x" % random.getrandbits(64)


def main():
    root_dir = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = ts.render(root_dir)
    nodes = [start(image, config(copy.deepcopy(relay), control), tag)
             for control, tag in ((False, "A"), (True, "B"))]
    (name_a, port_a, work_a), (name_b, port_b, work_b) = nodes
    try:
        def send(spans):
            for _, port, _ in nodes:
                ts.post(port, spans)

        svc = "core-provider"
        # Ids and span ids are fixed up front so a child names its root before the root is sent.
        a_ids = [(ts.tid(), sid()) for _ in range(N)]     # (a): first span now, acted root at +35s
        d_ids = [(ts.tid(), sid()) for _ in range(N)]     # (d): first span now, root +25s, error child +45s
        b_id, b_root = ts.tid(), sid()                    # (b): short acted trace, all at once

        t0 = time.time()
        for t, root in a_ids:
            send([ts.span(t, svc, "observe", {"provider_runtime.step": "observe"}, parent=root)])
        for t, root in d_ids:
            send([ts.span(t, svc, "observe", {"provider_runtime.step": "observe"}, parent=root)])
        send([ts.span(b_id, svc, "reconcile", {"provider_runtime.acted": True}, span_id=b_root),
              ts.span(b_id, svc, "observe", {"provider_runtime.step": "observe"}, parent=b_root)])

        sent = {25: False, 35: False, 45: False}
        b_exported = None
        end = 80
        while time.time() - t0 < end:
            el = time.time() - t0
            if b_exported is None and b_id in ts.kept_traces(work_a / "out"):
                b_exported = el
            if el >= 25 and not sent[25]:
                for t, root in d_ids:
                    send([ts.span(t, svc, "reconcile", span_id=root)])
                sent[25] = True
            if el >= 35 and not sent[35]:
                for t, root in a_ids:
                    send([ts.span(t, svc, "reconcile", {"provider_runtime.acted": True}, span_id=root)])
                sent[35] = True
            if el >= 45 and not sent[45]:
                for t, root in d_ids:
                    send([ts.span(t, svc, "late child", status=2, parent=root)])
                sent[45] = True
            time.sleep(0.5)
        kept_a = ts.kept_traces(work_a / "out")
        kept_b = ts.kept_traces(work_b / "out")
    finally:
        for name, _, _ in nodes:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)

    failed = False

    def check(ok, text):
        nonlocal failed
        failed |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {text}")

    whole_a = sum(1 for t, _ in a_ids if len(kept_a.get(t, [])) == 2)
    check(whole_a == N, f"(a) acted root 35s after the first span, chart config: {whole_a}/{N} kept whole, expected all")
    drop_b = sum(1 for t, _ in a_ids if t in kept_b)
    check(drop_b <= 8, f"(c) control, same trace under decision_wait 30s: {drop_b}/{N} kept, expected about 5% (at most 8)")
    check(b_exported is not None and 25 < b_exported < 50,
          f"(b) short acted trace exported {'%.1fs' % b_exported if b_exported is not None else 'never'} after it arrived "
          f"(expected 25-50s, about 30s after its root, not 120s)")
    d_whole_a = sum(1 for t, _ in d_ids if len(kept_a.get(t, [])) == 3)
    check(d_whole_a == N, f"(d) child ending 20s after the root, chart config: {d_whole_a}/{N} kept whole, expected all")
    d_b = sum(1 for t, _ in d_ids if t in kept_b)
    check(d_b <= 8, f"(d) control, same child under decision_wait 30s: {d_b}/{N} kept, expected about 5% (at most 8)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
