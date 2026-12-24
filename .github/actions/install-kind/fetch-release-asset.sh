#!/usr/bin/env bash
# fetch-release-asset.sh OWNER/REPO TAG ASSET SHA256 OUTFILE
#
# Downloads one GitHub release asset and checks it against a sha256 pinned by the caller.
# Two ways, tried in turn, because the public download address answers 403 for minutes when many
# jobs start at once from the same addresses (2026-12-24, four tries within seven seconds, all 403):
#   1. the public address, no login;
#   2. GitHub's API with the job's own token (GITHUB_TOKEN), which has a limit of its own.
# Six rounds with growing pauses, about four minutes in all. A file with the wrong sha256 is never
# kept; a wrong sha256 on a complete download is final and is not tried again.
set -euo pipefail
repo=$1 tag=$2 asset=$3 sha=$4 out=$5
pauses=(${FETCH_PAUSES:-5 15 30 60 120})

public() {
  curl -fsSL --connect-timeout 15 --max-time 120 -o "$out" \
    "https://github.com/${repo}/releases/download/${tag}/${asset}"
}
with_token() {
  [ -n "${GITHUB_TOKEN:-}" ] || { echo "no GITHUB_TOKEN, skipping the API"; return 1; }
  local url
  # curl drops the Authorization header when the API redirects to another host.
  url=$(curl -fsS --connect-timeout 15 --max-time 60 -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    "https://api.github.com/repos/${repo}/releases/tags/${tag}" |
    jq -er --arg n "$asset" '.assets[] | select(.name == $n) | .url') || return 1
  curl -fsSL --connect-timeout 15 --max-time 120 -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Accept: application/octet-stream" -o "$out" "$url"
}

for round in 0 1 2 3 4 5; do
  for way in public with_token; do
    rm -f "$out"
    if "$way"; then
      if echo "${sha}  ${out}" | sha256sum -c - >/dev/null 2>&1; then
        echo "${asset} ${tag}: ${way}, sha256 as pinned"
        exit 0
      fi
      echo "::error::${asset} ${tag} from ${repo}: downloaded, but the sha256 is not the pinned one" >&2
      rm -f "$out"
      exit 1
    fi
    echo "${asset} ${tag}: ${way} gave no file (round $((round + 1)))"
  done
  if [ "$round" -lt "${#pauses[@]}" ]; then sleep "${pauses[$round]}"; fi
done
echo "::error::${asset} ${tag} from ${repo}: no answer with the file after 6 rounds" >&2
exit 1
