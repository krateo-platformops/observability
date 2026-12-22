#!/bin/sh
# One command: the CPU the URL-credential masking statements of otel-collector-daemonset add per log record.
#   hack/measure-url-masking-cost.sh > url-masking-cost.tsv
# Needs docker, helm, python3 with PyYAML, and the vendored subchart archive of charts/otel-collector-daemonset.
# Runs the chart's own `transform` processor in the chart's own collector image with and without the masking statements, interleaved,
# 200000 records per run, 3 paired runs per load, on a container capped at 2 CPUs. Writes TSV to stdout (columns: load, run, records,
# cpu_s_without, cpu_s_with, us_per_record_added); errors go to stderr. Loads: 3pct = typical pod-log lines of which 3% quote a
# URL without a credential; all = worst case, every line quotes a URL with userinfo and a credential. Run it on an otherwise idle machine
# and read the `median` rows; a figure taken on a laptop's docker VM is provisional. Not part of CI.
set -eu
cd "$(dirname "$0")/.."
ONLY=bench python3 tests/otlp-log-routing-docker.py . | awk -F'\t' '$1 == "TSV" { sub(/^TSV\t/, ""); print }'
