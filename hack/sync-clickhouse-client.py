#!/usr/bin/env python3
"""Copy hack/templates/_clickhouse-client-tls.tpl (value clickhouse.tls for a clickhouse-client script, ONE definition) into every chart that runs
clickhouse-client, byte for byte. `--check` copies nothing and exits 1 when a copy differs or is missing (CI runs it).

    python3 hack/sync-clickhouse-client.py            # write the copies
    python3 hack/sync-clickhouse-client.py --check    # fail on drift
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCE = ROOT / "hack" / "templates" / "_clickhouse-client-tls.tpl"
CHARTS = ["krateo-audit-worm", "krateo-llm-usage-writer", "krateo-observability", "krateo-portal-rollup", "krateo-slo-rollup", "krateo-store-backup"]


def main():
    want = SOURCE.read_bytes()
    bad = []
    for c in CHARTS:
        dst = ROOT / "charts" / c / "templates" / SOURCE.name
        if "--check" in sys.argv:
            if not dst.is_file() or dst.read_bytes() != want:
                bad.append(str(dst.relative_to(ROOT)))
        else:
            dst.write_bytes(want)
    if bad:
        print("differs from hack/templates/_clickhouse-client-tls.tpl (run python3 hack/sync-clickhouse-client.py): " + ", ".join(bad))
        return 1
    print(("in step: " if "--check" in sys.argv else "written: ") + ", ".join(CHARTS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
