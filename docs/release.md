---
type: Runbook
title: clickstack-chart — release
description: How a release ships — a plain-semver tag publishes every first-class chart at its own literally-pinned version to oci://ghcr.io/krateo-platformops/charts.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [release, ci, oci]
timestamp: 2026-08-07T00:00:00Z
---

# Release

This repo uses the canonical shape-agnostic
[`release-oci.yaml`](../.github/workflows/release-oci.yaml) workflow (byte-identical across
krateo-* package repos). One tag publishes **all six charts**, each at its own version.

## The runbook

1. **Bump the changed chart's `version` in its `Chart.yaml`** — all six charts are
   *literally pinned* (no `CHART_VERSION` placeholder), so the chart version is authored in
   the PR, not derived from the tag. **This is mandatory for any behavioral change**:
   `core-provider`/helm cache charts by version tag and never re-pull an unchanged version
   ([configuration → gotchas](./configuration.md)). Keep the `Chart.yaml` comment history
   (each bump documents why). For the operator wrappers, bump `appVersion` + the aliased
   upstream dependency pin together when moving to a new upstream operator release, and
   replace the vendored `.tgz` as described in [Bumping a subchart](#bumping-a-subchart).
2. **Merge to `main`** with PR CI green: [`lint.yaml`](../.github/workflows/lint.yaml)
   (helm lint + schema well-formedness + render smoke per chart, and the docs-standard
   lint), plus the org security workflow.
3. **Qualify the commit, then tag it.** Dispatch
   [`release-candidate.yaml`](../.github/workflows/release-candidate.yaml) on the candidate SHA
   (`gh workflow run release-candidate.yaml --ref main -f ref=<sha>`; the default `ref` is `main`) and
   **tag that SHA only if the run's `gate` job is green.** Do not read "every run on the SHA is green"
   as the rule: most `check-*` workflows are path-filtered on push, so on a test-only or CI-only commit
   they do not run at all and are absent rather than red (tag 3.1.136 sat on such a commit and published
   chart changes whose own push runs had failed). The release-candidate run calls every test workflow
   (lint, vendored subcharts, helm-unittest, render, docker and kind suites, preflight-refs) unfiltered on
   that one SHA; a skipped, cancelled or failed job turns `gate` red. It excludes only what publishes
   (`release-oci`, `release-notes`) or runs against external systems (`security`,
   `check-vendored-upstream`); the table is in the workflow header and in
   `hack/check-release-candidate-coverage.py`, which `lint.yaml` runs on every pull request so a new
   check workflow cannot be left out. A green run on one SHA says nothing about another: re-dispatch if
   `main` moved and you tag a different commit.

   **Tag with plain semver — `X.Y.Z`, no `v` prefix.** The workflow triggers on
   `[0-9]+.[0-9]+.[0-9]+` only. Historically this repo's tags track the upstream
   clickstack line (`3.0.x`, `3.1.0`) — the tag value does not touch chart versions here
   (no placeholders), it only triggers the publish.
4. **CI publishes** every first-class chart (any `Chart.yaml` not vendored inside another
   chart's `charts/`) to `oci://ghcr.io/krateo-platformops/charts` — the artifact name is
   the **chart name**: `clickhouse-operator`, `mongodb-operator`, `krateo-observability`,
   `otel-collector-deployment`, `otel-collector-daemonset`, `krateo-sse-proxy`. Upstream
   dependencies (`clickstack`, `opentelemetry-collector`, the vendored `clickhouse-operator-helm`
   / `community-operator` `.tgz` under each operator chart's `charts/`) are
   vendored (committed under each chart's `charts/`, nothing is downloaded by CI) and skipped by discovery.
   Then the `chart-tags` job creates a lightweight tag `<chart>-<version>` at the released commit for every
   chart version that has none (`otel-collector-daemonset-0.1.38`), so a deployed chart version is a ref of
   this repository. It never moves a tag, and these names trigger no workflow. A chart whose version did not
   change is tagged by the first release after the job exists; that commit holds the same chart, because an
   unchanged version is published again only if its contents are identical.
5. **Wire the consumers**: bump the version pin in the installer's component pins (and, for
   standalone installs, [`compositiondefinition.yaml`](../compositiondefinition.yaml)).
   A wrapper-version bump changes the composition CR apiVersion
   (`v0-1-11` style — [api](./api.md)); note that a composition chart-version bump is
   handled by cdc as an in-place handover, but stateful re-rolls of ClickHouse/Keeper are
   the risk to watch on live clusters.

## Verify

```sh
helm show chart oci://ghcr.io/krateo-platformops/charts/krateo-observability --version <X.Y.Z>
```

Image versions are pinned inside values (`otel-collector:1.0.2`, `sse-proxy:1.1.2`) and ship
from their own code repos (`krateo-platformops/otel-collector`,
`krateo-platformops/sse-proxy`) — releasing a new image requires a chart values bump here
plus a chart version bump.

## The list of published charts

`published-charts.yaml` at the repo root lists, sorted, the `name:` of every `charts/*/Chart.yaml`. It exists so a
consumer can check its own mirror of this repo's charts against a file instead of hand-copying names. Installer's
retraction gate reads it to know which charts `retracted-versions.yaml` can speak for. `tests/retracted-versions.py`
fails when the list differs from the charts directory (a missing name, an extra name, a duplicate or an unsorted
list), and `tests/retracted-versions-refusal.py` shows it refusing each of those. Both run in
the `retracted-versions` entries of `hack/static-checks.yaml`, run by `check-static.yaml` on every pull request and push. Adding,
renaming or removing a chart means updating the file in the same PR.

## Bumping a subchart

Every Helm subchart a chart depends on (`clickstack`, `opentelemetry-collector`, `clickhouse-operator-helm`,
`mongodb-kubernetes`) is **vendored**: the exact upstream archive is committed at
`charts/<chart>/charts/<name>-<version>.tgz`, and CI jobs read it from the checkout. No job runs
`helm dependency build`, `helm dependency update` or `helm repo add` for these: GitHub answered some of the
~30 parallel release-asset downloads per push with errors, and a re-run was the only cure. `helm lint`,
`helm template`, `helm package` and `helm install` read `charts/*.tgz` directly, so nothing else changes
locally either (the loop in [usage](./usage.md#local-validation) has no `dependency build`).

To move a subchart, one PR carries all of:

1. the new archive at `charts/<chart>/charts/<name>-<version>.tgz` (get it once with
   `helm pull <repo>/<name> --version <version>`; delete the old `.tgz`; `.gitignore` un-ignores exactly
   `charts/*/charts/*.tgz`);
2. `Chart.yaml`: the dependency `version`;
3. `Chart.lock`: the same version (`helm dependency update charts/<chart>` writes it, or edit it by hand);
4. `hack/vendored-subcharts.json`: `path`, `version` and the new `sha256` (`shasum -a 256 <file>`);
5. the chart's own `version` bump, as for any behavioural change.

The `vendored-subcharts` entries of [`hack/static-checks.yaml`](../hack/static-checks.yaml) (run by
[`check-static.yaml`](../.github/workflows/check-static.yaml)) run
`hack/check-vendored-subcharts.py` on every PR and push, with no network: a missing or altered archive, a
dependency with no archive, an archive nothing depends on, or a `Chart.lock` that disagrees with `Chart.yaml`
fails it. [`check-vendored-upstream.yaml`](../.github/workflows/check-vendored-upstream.yaml) is the only place
CI fetches a subchart: weekly and by hand, one job pulls each manifest entry from its upstream repository and
fails if the `sha256` differs, which proves the committed bytes are upstream's. It never runs on a pull
request, so run it with `workflow_dispatch` on the branch after a bump if you want that proof before merging.

Suites that compare against an older commit (`clickstack-render.py --old`, the kind upgrade suite) extract a
commit that has no archives. `python3 tests/vendored.py seed-old <old chart> <current chart>` copies in the
archive that commit's `Chart.lock` pins: from the current chart's `charts/` when the version is the same,
else from `tests/fixtures/old-subcharts/`; it fails with a message when neither has it, and never fetches.

Those fixtures (clickstack 3.2.0 and 3.5.0, for the kind upgrade suite's older entries) are test files, not
chart dependencies. They sit in the `fixtures` section of `hack/vendored-subcharts.json`, are held by
`check-vendored-subcharts.py` (sha256, content, no unlisted file) and re-pulled weekly by
`check-vendored-upstream.yaml`. To add an old-release test entry whose clickstack version has no archive, commit
it there with its manifest entry; when an entry is retired, remove its fixture and manifest entry.

The release itself runs the org-wide reusable workflow, which still tries `helm dependency build` once and,
when that fails, packages "with what is vendored" (it warns and carries on), so a GitHub error there no longer
changes or blocks a release.

## The static checks (one job)

About forty short checks need no docker and no kind cluster: they read the repository and render charts with helm. They are the entries
of [`hack/static-checks.yaml`](../hack/static-checks.yaml), run one after the other by `hack/run-static-checks.py` in the one job of
[`check-static.yaml`](../.github/workflows/check-static.yaml) (every pull request, every push to `main`, and the release-candidate gate).
Every entry runs whatever the one before it did, every red one is shown, and a check that ran nothing (exit 0 with no output, a
`helm unittest` with no cases or fewer than its floor, a script that is missing) is red, not green.
`hack/check-static-controls.py` runs last: it checks that every script the replaced jobs ran is an entry, that the runner itself can go red,
and, per entry, that replacing its script (or corrupting its first declared input) turns exactly that entry red.

To add a check, add an entry (the format is in the first lines of `hack/run-static-checks.py`): a title, where it comes from (`was`), the
command, and an `inputs` file the control may corrupt. Do not add a workflow file for it: `release-candidate.yaml` may reference at most 50
workflows, nested ones included, and `hack/check-release-candidate-coverage.py` counts them all (its own and the shared ones). A check that needs
docker or kind stays a job of a `check-*` workflow.
