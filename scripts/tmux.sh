#!/usr/bin/env bash
# A separate tmux server for each checkout, even across Git worktrees.
set -euo pipefail

if ! command -v tmux >/dev/null; then
    echo "Install tmux first (see setup/README.md)." >&2
    exit 1
fi

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
case $(uname -s) in
    Darwin) identity=$(stat -f '%d-%i' "$root") ;;
    *) identity=$(stat -c '%d-%i' "$root") ;;
esac
socket="cursus-$identity"
export CURSUS_TMUX_CONF="$root/setup/tmux.conf"

exec tmux -L "$socket" -f "$CURSUS_TMUX_CONF" new-session -As cursus -c "$root"
