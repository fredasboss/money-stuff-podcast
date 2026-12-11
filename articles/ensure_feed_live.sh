#!/usr/bin/env bash
# Makes sure the newest episode actually shows up on the public feed.
# If GitHub Pages fails to publish, ask it to rebuild (up to 2 times).
# If it still isn't live, exit with an error so GitHub sends a failure email.
#   usage: ensure_feed_live.sh <local feed file> <public feed URL>
set -u
FEED_FILE="$1"
FEED_URL="$2"
NEWEST=$(grep -o '<enclosure url="[^"]*"' "$FEED_FILE" | head -1 | cut -d'"' -f2)
echo "Waiting for $NEWEST to appear on $FEED_URL"

wait_live() {   # up to ~10 minutes
  for i in $(seq 1 30); do
    if curl -fsS "$FEED_URL?check=$(date +%s)" | grep -qF "$NEWEST"; then return 0; fi
    sleep 20
  done
  return 1
}

for attempt in 0 1 2; do
  if [ "$attempt" -gt 0 ]; then
    echo "Feed not updated yet - asking GitHub Pages to rebuild (retry $attempt)"
    curl -fsS -X POST \
      -H "Authorization: Bearer $GITHUB_TOKEN" \
      -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/$GITHUB_REPOSITORY/pages/builds" || true
  fi
  if wait_live; then echo "Feed is live"; exit 0; fi
done

echo "::error::The new episode never appeared on the public feed after 2 rebuilds."
exit 1
