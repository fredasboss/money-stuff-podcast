#!/usr/bin/env bash
# Frees the space used by episodes that have already dropped out of the podcast feeds.
# Deleted audio files stay in the project's history forever unless they are stripped out.
# Everything in the current version (feeds, current episodes, code) and the history of the
# code is kept; the result is checked before anything is published.
#   usage: clean_storage.sh <branch> [min MB of old audio before bothering]
set -euo pipefail
BRANCH="$1"; MIN_MB="${2:-300}"
REMOTE=$(git remote get-url origin)
BEFORE=$(git rev-parse HEAD); TREE=$(git rev-parse 'HEAD^{tree}')
LISTS=$(mktemp -d)
git ls-tree -r HEAD | awk '{print $3}' | sort -u > "$LISTS/current"
git rev-list --objects HEAD | git cat-file --batch-check='%(objectname) %(objecttype) %(objectsize) %(rest)' \
  | awk '$2=="blob" && $NF ~ /\.mp3$/ {print $1, $3}' | sort -u > "$LISTS/audio"
awk 'NR==FNR{c[$1]=1;next} !($1 in c)' "$LISTS/current" "$LISTS/audio" > "$LISTS/old"
MB=$(awk '{s+=$2} END{printf "%d", s/1000000}' "$LISTS/old")
echo "Old episodes in history: $(wc -l < "$LISTS/old") files, $MB MB"
if [ "$MB" -lt "$MIN_MB" ]; then echo "Less than $MIN_MB MB; nothing to do yet"; exit 0; fi

cut -d' ' -f1 "$LISTS/old" > "$LISTS/ids"
git filter-repo --force --refs HEAD --strip-blobs-with-ids "$LISTS/ids"
[ "$(git rev-parse 'HEAD^{tree}')" = "$TREE" ] || { echo "::error::Current files changed; not publishing"; exit 1; }
git remote get-url origin >/dev/null 2>&1 || git remote add origin "$REMOTE"
# only replaces the branch if nobody has published since we started
git push --force-with-lease="refs/heads/$BRANCH:$BEFORE" origin "HEAD:refs/heads/$BRANCH"
echo "Freed about $MB MB"
