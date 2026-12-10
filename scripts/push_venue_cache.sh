#!/usr/bin/env bash
# Run on the VM: scrape the blocked venues and push cache/*.json to the unprotected `venue-cache` branch.
# Usage: push_venue_cache.sh /path/to/improv-nyc-aggregator-clone
# Uses whatever git credentials the VM already has. Commits only when something changed.
set -euo pipefail
REPO="${1:?usage: push_venue_cache.sh <repo clone path>}"
PY="${PYTHON:-python3}"
BRANCH=venue-cache
WT="$(mktemp -d /var/tmp/venue-cache-wt.XXXXXX)"
trap 'git -C "$REPO" worktree remove --force "$WT" >/dev/null 2>&1 || true; rm -rf "$WT"' EXIT

git -C "$REPO" fetch origin "$BRANCH" 2>/dev/null || true
rm -rf "$WT"
if git -C "$REPO" rev-parse --verify -q "origin/$BRANCH" >/dev/null; then
  git -C "$REPO" worktree add -B "$BRANCH" "$WT" "origin/$BRANCH"
else
  git -C "$REPO" worktree add --detach "$WT"
  git -C "$WT" checkout --orphan "$BRANCH"
  git -C "$WT" rm -rf . >/dev/null 2>&1 || true
fi

mkdir -p "$WT/cache"
if ! (cd "$REPO" && "$PY" scripts/cache_blocked_venues.py --out "$WT/cache"); then
  echo "venue-cache: scrape failed for all venues, not pushing" >&2
  exit 1
fi

git -C "$WT" add cache/*.json
# fetched_at changes every run, so any successful scrape yields a commit
if git -C "$WT" diff --cached --quiet; then
  echo "venue-cache: no changes"
else
  git -C "$WT" -c user.name="venue-cache" -c user.email="venue-cache@users.noreply.github.com" \
    commit -q -m "venue cache $(date -u +%Y-%m-%dT%H:%MZ)"
  git -C "$WT" push origin "$BRANCH"
fi
