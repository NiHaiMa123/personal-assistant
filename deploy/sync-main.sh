#!/bin/sh
# Run in the developer checkout as its owner. Only committed main travels upstream.
set -eu
export GIT_TERMINAL_PROMPT=0
test "$(git symbolic-ref --short HEAD)" = main
test "$(git remote get-url --push origin)" = 'git@github.com:NiHaiMa123/personal-assistant.git'
exec 9>"$(git rev-parse --git-path pa-main-sync.lock)"
flock -n 9 || exit 0
git fetch --quiet --no-tags origin refs/heads/main:refs/remotes/origin/main
upstream=$(git rev-parse refs/remotes/origin/main)
local_head=$(git rev-parse refs/heads/main)
test "$local_head" != "$upstream" || exit 0
if ! git merge-base --is-ancestor "$upstream" "$local_head"; then
    if [ -n "$(git status --porcelain)" ]; then
        echo "Incoming main commits await a clean worktree."
        exit 0
    fi
    next=$upstream
    if ! git merge-base --is-ancestor "$local_head" "$upstream"; then
        tree=$(git merge-tree --write-tree "$local_head" "$upstream") || {
            echo "Conflicting main commits need reconciliation." >&2
            exit 1
        }
        next=$(git commit-tree "$tree" -p "$local_head" -p "$upstream" -m 'Merge concurrent main updates')
    fi
    git -c core.hooksPath=/dev/null merge --ff-only "$next"
fi
git push --porcelain origin refs/heads/main:refs/heads/main
