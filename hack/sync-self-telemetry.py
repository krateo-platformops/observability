#!/usr/bin/env python3
"""Copy hack/templates/_self-telemetry.tpl (the collectors' own statistics) and hack/templates/_clickhouse-tls.tpl (config.clickhouseTls), each the ONE definition, into every collector chart that
uses it, byte for byte. `--check` copies nothing and exits 1 when a copy differs or is missing (CI runs it).

    python3 hack/sync-self-telemetry.py            # write the copies
    python3 hack/sync-self-telemetry.py --check    # fail on drift
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCES = ["_self-telemetry.tpl", "_clickhouse-tls.tpl"]  # each has ONE definition in hack/templates and a byte-for-byte copy in every collector chart
CHARTS = ["otel-collector-daemonset", "otel-collector-deployment", "otel-collector-gateway", "otel-collector-tailsampling"]


def main():
    bad = []
    for name in SOURCES:
        want = (ROOT / "hack" / "templates" / name).read_bytes()
        for c in CHARTS:
            dst = ROOT / "charts" / c / "templates" / name
            if "--check" in sys.argv:
                if not dst.is_file() or dst.read_bytes() != want:
                    bad.append(str(dst.relative_to(ROOT)))
            else:
                dst.write_bytes(want)
    if bad:
        print("differs from hack/templates (run python3 hack/sync-self-telemetry.py): " + ", ".join(bad))
        return 1
    print(("in step: " if "--check" in sys.argv else "written: ") + ", ".join(SOURCES) + " in " + ", ".join(CHARTS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
