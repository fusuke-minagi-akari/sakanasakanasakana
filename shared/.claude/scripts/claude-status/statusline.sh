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

# account marker — only shown on the backup accounts (~/.claude-c -> [acct-c], ~/.claude-c2 -> [acct-c2])
ACCT=claude
CFG=${CLAUDE_CONFIG_DIR:-}; CFG=${CFG%/}
case "$CFG" in "$HOME"/.claude-c*) ACCT=${CFG##*/.}; parts+=("[acct-${ACCT#claude-}]");; esac

# cache this account's rate limits for acct_pick.py (swap-auto / claude-auto / /balance) + "→swap-c" hint
hint=$(printf '%s' "$INPUT" | python3 "$HOME/.claude/scripts/acct_pick.py" --record "$ACCT" 2>/dev/null)
[ -n "$hint" ] && parts+=("$hint")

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

# "✻ waiting: 1 wakeup…" while the stopped turn still has work pending — herdr reads this line as "working"
wait=$(bash "$HOME/.claude/hooks/herdr-claude-done.sh" line 2>/dev/null)
if [ -n "$wait" ]; then printf "\n%s" "$wait"; fi
