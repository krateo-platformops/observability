"""Whose lines a log alert reads: the tokens of defaultAlerts.alerts (%COLLECTED_LINE%, %OWN_PROBE%, ...) as templates/default-alerts.yaml fills them,
and the container a made-up line comes from. Read from the template, so a test never carries a second copy of the condition."""
import pathlib
import re

TEMPLATE = "charts/krateo-observability/templates/default-alerts.yaml"
# the container that writes the line, where it is not called like its Deployment (the charts' own names)
CONTAINER = {"krateo-certificate-probe": "probe", "krateo-llm-usage-writer": "writer", "krateo-alert-provider": "handler", "nightly-review": "review"}


def tokens(root):
    block = re.search(r"\{\{- \$lineTokens := dict\n(.*?) \}\}\n", (pathlib.Path(root) / TEMPLATE).read_text(), re.S)
    found = dict(re.findall(r'^\s*"(%[A-Z_]+%)" "(.*)"$', block[1], re.M)) if block else {}
    if len(found) != (block[1].count("\n") + 1 if block else -1) or "%COLLECTED_LINE%" not in found:
        raise SystemExit(f"FAIL the line tokens were not read from {TEMPLATE}: {sorted(found)}")
    return found


def fill(root, where):
    for token, sql in tokens(root).items():
        where = where.replace(token, sql)
    return where.replace("%FOREIGN_LEFT_OUT%", "")   # nothing while defaultAlerts.foreignWorkloads is empty


def container(service):
    return CONTAINER.get(service, service)
