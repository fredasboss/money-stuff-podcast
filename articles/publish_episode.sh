#!/usr/bin/env bash
# Adds the finished episode to the newest version of the feed and publishes it.
# Several emails can be converted at the same time; if another one publishes first,
# start again from its version of the feed so neither episode is lost.
set -u
if [ ! -f episode.json ]; then echo "No new episode (email skipped)"; exit 0; fi
git config user.name "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"
SAVED=$(mktemp -d)
MP3=$(python -c "import json;print(json.load(open('episode.json'))['filename'])")
cp "articles/audio/$MP3" "$SAVED/episode.mp3"
cp episode.json "$SAVED/episode.json"

for i in $(seq 1 12); do
  git fetch -q origin main && git reset -q --hard origin/main || { sleep 5; continue; }
  mkdir -p articles/audio
  cp "$SAVED/episode.mp3" "articles/audio/$MP3"
  python articles/process_article.py --add-to-feed "$SAVED/episode.json" || exit 1
  git add -A articles/
  if git diff --cached --quiet; then echo "Already published"; exit 0; fi
  git commit -q -m "Add article episode"
  if git push -q origin HEAD:main; then echo "Published on try $i"; exit 0; fi
  echo "Another episode was published first; trying again"
  sleep $((RANDOM % 8 + 3))
done
echo "::error::Could not publish the episode"
exit 1
