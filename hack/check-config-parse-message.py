#!/usr/bin/env python3
"""A collector chart whose configuration is not valid YAML is refused by name: the render fails and the message names the setting
(opentelemetry-collector.config). Renders each collector chart with a value that breaks the configuration text and asserts that.
Needs helm. Run from the repository root."""
import pathlib, subprocess, sys, tempfile

WORD = "MADEUPWORD"
# a value whose template output breaks the YAML text
VALUE = "{{ printf `%c%c    zz: *" + WORD + "%c    q: %c` 39 10 10 39 }}"
VALUES = "opentelemetry-collector:\n  config:\n    exporters:\n      debug:\n        verbosity: '" + VALUE + "'\n"
CHARTS = {
    "otel-collector-daemonset": [],
    "otel-collector-deployment": ["--set", "opentelemetry-collector.config.exportCollector.endpoint=exp.krateo-system.svc:4317"],
    "otel-collector-gateway": [],
    "otel-collector-tailsampling": [],
}

def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    bad = 0
    assert WORD in VALUES
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / "bad.yaml"
        f.write_text(VALUES)
        for chart, extra in CHARTS.items():
            r = subprocess.run(["helm", "template", "x", str(root / "charts" / chart), "-f", str(f)] + extra, capture_output=True, text=True)
            msg = r.stderr
            ok = r.returncode != 0 and "opentelemetry-collector.config is not valid YAML" in msg and WORD not in msg and "does not parse" not in msg
            print(("ok   " if ok else "FAIL ") + chart + ("" if ok else ": rc=%d, message: %s" % (r.returncode, msg.replace(WORD, "<WORD>")[:300])))
            bad += not ok
    sys.exit(1 if bad else 0)

main()
