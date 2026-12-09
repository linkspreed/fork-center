#!/usr/bin/env bash
# Start a Fork Center request from macOS/Linux/Git Bash.
#   tools/fork-center.sh add https://github.com/owner/repo
#   TARGET=my-monorepo tools/fork-center.sh add owner/app owner/api
#   TARGET=my-monorepo tools/fork-center.sh sync
# Optional env: TARGET, LAYOUT (auto|mirror|monorepo), AUTO_MERGE_SAFE=true, KEEP_ACTIONS=true, FORK_CENTER_REPO
set -euo pipefail
op="${1:?operation: add | sync | remove | unregister}"; shift || true
hub="${FORK_CENTER_REPO:-$(gh api user --jq .login)/fork-center}"
disable=true; [ "${KEEP_ACTIONS:-false}" = "true" ] && disable=false
args=(workflow run fork-center-manage.yml --repo "$hub" -f "operation=$op" -f "layout=${LAYOUT:-auto}"
      -f "auto_merge_safe=${AUTO_MERGE_SAFE:-false}" -f "disable_actions=$disable")
[ $# -gt 0 ] && args+=(-f "sources=$*")
[ -n "${TARGET:-}" ] && args+=(-f "target=$TARGET")
gh "${args[@]}"
echo "Started: https://github.com/$hub/actions/workflows/fork-center-manage.yml"
