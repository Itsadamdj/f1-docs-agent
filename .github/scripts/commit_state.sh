#!/usr/bin/env bash
# Commit and push the notifier's state files, if they changed.
# Run after every change during a long poll, and once more at the end of the job.
set -euo pipefail

git config user.name "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"

git add -A -- 'notify_state*.json'
# GitHub disables scheduled workflows after 60 days without repository activity,
# which the winter break can exceed. Make some once 30 days have passed.
if (( $(date +%s) - $(git log -1 --format=%ct) > 30 * 86400 )); then
  date -u +%F > .github/keepalive
  git add .github/keepalive
fi
if ! git diff --cached --quiet; then
  git commit -qm "F1 notifier: update seen-docs state [skip ci]"
fi

# Also pushes commits left over from an earlier failed push.
branch="${GITHUB_REF_NAME:-$(git branch --show-current)}"
for attempt in 1 2 3; do
  if git pull -q --rebase --autostash origin "$branch"; then
    if [[ "$(git rev-parse HEAD)" == "$(git rev-parse FETCH_HEAD)" ]]; then
      exit 0
    fi
    git push -q origin "HEAD:$branch" && exit 0
  else
    git rebase --abort 2>/dev/null || true
  fi
  sleep $((attempt * 3))
done
echo "::error::Could not push notifier state."
exit 1
