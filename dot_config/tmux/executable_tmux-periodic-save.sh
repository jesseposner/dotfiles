#!/usr/bin/env bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export HOME="${HOME:-$(eval echo ~)}"
# launchd starts with POSIX/C locale; tmux 3.8a sanitizes tab delimiters in
# list-panes/list-windows/display-message to '_' unless a UTF-8 locale is set,
# which silently breaks tmux-resurrect's TSV parser.
export LANG="${LANG:-en_US.UTF-8}"
export LC_CTYPE="${LC_CTYPE:-en_US.UTF-8}"

SAVE_SCRIPT="$HOME/.tmux/plugins/tmux-resurrect/scripts/save.sh"
LOCK_DIR="/tmp/tmux-periodic-save-${UID:-$(id -u)}.lock"

# Pause periodic saves while a recovery snapshot is frozen.
[ -f "$HOME/.local/share/tmux/SAVE_FROZEN" ] && exit 0

# Nothing to save if no tmux server is running.
tmux list-sessions >/dev/null 2>&1 || exit 0
[ -x "$SAVE_SCRIPT" ] || exit 0

# Non-blocking lock so overlapping saves cannot corrupt resurrect output.
# Reclaim a stale lock older than 10 minutes in case a prior run died hard.
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
	if find "$LOCK_DIR" -maxdepth 0 -mmin +10 2>/dev/null | grep -q .; then
		rmdir "$LOCK_DIR" 2>/dev/null || true
		mkdir "$LOCK_DIR" 2>/dev/null || exit 0
	else
		exit 0
	fi
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

"$SAVE_SCRIPT" quiet
tmux set-option -gq "@continuum-save-last-timestamp" "$(date +%s)" >/dev/null 2>&1 || true
