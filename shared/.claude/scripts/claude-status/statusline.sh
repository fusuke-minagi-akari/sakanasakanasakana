#!/usr/bin/env bash
# Claude Code statusline: plugin badge (ponytail/caveman) + status.claude.com dot.
# Wired via settings.json "statusLine.command". Composed HERE rather than by
# editing the caveman plugin script — the plugin cache is overwritten on update.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INPUT=$(cat)          # Claude Code feeds session JSON on stdin
parts=()

# plugin badge — plugin-statusline.sh resolves whichever of ponytail/caveman is
# enabled from installed_plugins.json, so it survives version bumps and swaps.
BADGE="$HOME/.claude/hooks/plugin-statusline.sh"
if [ -f "$BADGE" ]; then
  out=$(printf '%s' "$INPUT" | bash "$BADGE" 2>/dev/null)
  [ -n "$out" ] && parts+=("$out")
fi

# account marker — only shown on the backup account (claude-c / swap-c)
[ "${CLAUDE_CONFIG_DIR:-}" = "$HOME/.claude-c" ] && parts+=("[acct-c]")

if [ -f "$HERE/ratelimit.sh" ]; then
  out=$(printf '%s' "$INPUT" | bash "$HERE/ratelimit.sh" 2>/dev/null)
  [ -n "$out" ] && parts+=("$out")
fi

if [ -f "$HERE/segment.sh" ]; then
  out=$(bash "$HERE/segment.sh" 2>/dev/null)
  [ -n "$out" ] && parts+=("$out")
fi

printf '%s' "$(IFS=' '; echo "${parts[*]:-}")"

# job progress line (written by `jobbar` from inside this session) — second line
job=$(bash "$HOME/.claude/scripts/jobbar/render.sh" "$(printf '%s' "$INPUT" | jq -r '.session_id // empty' 2>/dev/null)")
if [ -n "$job" ]; then printf "\n%s" "$job"; fi   # if, not &&: a non-zero exit hides the whole status line
