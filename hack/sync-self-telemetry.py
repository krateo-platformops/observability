#!/usr/bin/env python3
"""Copy hack/templates/_self-telemetry.tpl, the ONE definition of the collectors' own statistics, into every collector chart that
uses it, byte for byte. `--check` copies nothing and exits 1 when a copy differs or is missing (CI runs it).

    python3 hack/sync-self-telemetry.py            # write the copies
    python3 hack/sync-self-telemetry.py --check    # fail on drift
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCE = ROOT / "hack" / "templates" / "_self-telemetry.tpl"
CHARTS = ["otel-collector-daemonset", "otel-collector-deployment", "otel-collector-gateway", "otel-collector-tailsampling"]


def main():
    want = SOURCE.read_bytes()
    bad = []
    for c in CHARTS:
        dst = ROOT / "charts" / c / "templates" / "_self-telemetry.tpl"
        if "--check" in sys.argv:
            if not dst.is_file() or dst.read_bytes() != want:
                bad.append(str(dst.relative_to(ROOT)))
        else:
            dst.write_bytes(want)
    if bad:
        print("differs from hack/templates/_self-telemetry.tpl (run python3 hack/sync-self-telemetry.py): " + ", ".join(bad))
        return 1
    print(("in step: " if "--check" in sys.argv else "written: ") + ", ".join(CHARTS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
