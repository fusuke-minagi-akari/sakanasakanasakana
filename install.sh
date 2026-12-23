#!/usr/bin/env bash
# install.sh — link this repo's dotfiles into $HOME.
#
# Layout: files are grouped by OS applicability, each mirroring $HOME:
#   shared/   linked on every OS
#   macos/    linked only on Darwin   (launchd, md5, Homebrew paths)
#   linux/    linked only on Linux    (systemd, md5sum) — add units here
# The active set = shared/ + <detected-os>/.
#
# Rules:
#   * Plain files are SYMLINKED into $HOME (edit in repo = live instantly).
#     An existing real file is moved to ~/backup/<relpath> first; never clobbered.
#   * *.plist.tmpl is RENDERED (not linked) with $HOME baked in — launchd needs
#     absolute paths — then the launchd job is (re)loaded.
#   * *.example.* is SEEDED: copied to its de-example'd name only if that target
#     does not exist. Per-user configs (Slack/Notion ids, ssh hosts) stay local
#     and are never overwritten. Fill them in after first install.
#
# Not handled here: ~/.claude/hooks/herdr-agent-state.sh is herdr-managed —
# run `herdr integration install claude` to create it. See README.
#
# Usage:
#   ./install.sh            # install deps + link + render plist + seed + load launchd
#   ./install.sh --dry-run  # print actions, change nothing
#   ./install.sh --no-load  # skip the launchd (re)load step
#   ./install.sh --no-deps  # skip dependency install (herdr/kitty/CLI tools)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKUP="$HOME/backup"
DRY=0
LOAD=1
DEPS=1

for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --no-load) LOAD=0 ;;
    --no-deps) DEPS=0 ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "unknown arg: $a" >&2; exit 2 ;;
  esac
done

case "$(uname -s)" in
  Darwin) OS=macos ;;
  Linux)  OS=linux ;;
  *)      OS=unknown ;;
esac
LAYERS=(shared "$OS")

say() { printf '%s\n' "$*"; }
run() { if [ "$DRY" = 1 ]; then say "  [dry] $*"; else eval "$*"; fi; }

# link SRC DEST — back up an existing real DEST, then symlink SRC->DEST.
link() {
  local src="$1" dest="$2"
  run "mkdir -p '$(dirname "$dest")'"
  if [ -L "$dest" ]; then
    [ "$(readlink "$dest")" = "$src" ] && { say "  ok    $dest"; return; }
    run "rm -f '$dest'"
  elif [ -e "$dest" ]; then
    local bdir; bdir="$BACKUP/${dest#"$HOME"/}"
    run "mkdir -p '$(dirname "$bdir")'"
    run "mv '$dest' '$bdir'"
    say "  saved $dest -> $bdir"
  fi
  run "ln -s '$src' '$dest'"
  say "  link  $dest"
}

# seed SRC DEST — copy SRC to DEST only if DEST is missing.
seed() {
  local src="$1" dest="$2"
  if [ -e "$dest" ]; then say "  keep  $dest (exists)"; return; fi
  run "mkdir -p '$(dirname "$dest")'"
  run "cp '$src' '$dest'"
  say "  seed  $dest (fill in your values)"
}

# --- dependencies (herdr, kitty, CLI tools) before linking ---
# State-aware: installs on a bare machine, fills gaps on a half-built one,
# cleans + reinstalls corrupt pieces, skips anything already healthy.
if [ "$DEPS" = 1 ] && [ "$OS" != unknown ]; then
  # shellcheck source=lib/deps.sh
  . "$REPO/lib/deps.sh"
  install_deps
else
  say "deps: skipped"
fi

for layer in "${LAYERS[@]}"; do
  base="$REPO/$layer"
  [ -d "$base" ] || continue
  say "dotfiles: $layer -> \$HOME"
  while IFS= read -r src; do
    rel="${src#"$base"/}"
    case "$src" in
      *.plist.tmpl) continue ;;                        # rendered below
      *.example.*)
        # strip the ".example" marker from the basename for the target
        d="$(dirname "$rel")"; b="$(basename "$rel")"
        seed "$src" "$HOME/$d/${b/.example/}" ;;
      *) link "$src" "$HOME/$rel" ;;
    esac
  done < <(find "$base" -type f | sort)
done

# Codex uses the same skill directories as Claude.
# Codex skips a symlinked SKILL.md, so link the whole skill dir.
link "$REPO/shared/.claude/skills/double-check" "$HOME/.codex/skills/double-check"
link "$REPO/shared/.claude/skills/readable" "$HOME/.codex/skills/readable"
link "$REPO/shared/.claude/skills/wol" "$HOME/.codex/skills/wol"

# Japanese writing skill (yomiyasu, pinned) for Claude + Codex; its run records hold
# full drafts, so keep them in ~/.yomiyasu instead of each repo's .yomiyasu/.
if command -v gh >/dev/null; then
  for agent in claude-code:.claude codex:.codex; do
    # Ask gh where it put the skill: codex skills land in ~/.codex/skills or ~/.agents/skills depending
    # on the gh version, and re-installing exits non-zero ("already installed"), which aborts this script.
    if [ -e "$HOME/${agent#*:}/skills/yomiyasu/SKILL.md" ] ||
       gh skill list --agent "${agent%%:*}" --scope user --json skillName --jq '.[].skillName' 2>/dev/null | grep -qx yomiyasu; then
      say "  ok    yomiyasu (${agent%%:*})"; continue
    fi
    run "gh skill install nanaism/yomiyasu yomiyasu --agent ${agent%%:*} --scope user --pin v2.1.1" \
      || say "  warn  yomiyasu (${agent%%:*}) not installed (offline, gh too old or not logged in?)"
  done
else
  say "  skip  yomiyasu (gh not found)"
fi
grep -q YOMIYASU_STATE_DIR "$HOME/.zshenv" 2>/dev/null || run "echo 'export YOMIYASU_STATE_DIR=\"\$HOME/.yomiyasu\"' >> '$HOME/.zshenv'"

# Codex status line (ctx / 5h / weekly, like the Claude statusline). config.toml holds
# per-machine trust entries so it isn't tracked; just ensure the key under [tui].
CODEX_CFG="$HOME/.codex/config.toml"
CODEX_STATUS='status_line = ["model-with-reasoning", "context-used", "five-hour-limit", "weekly-limit", "git-branch"]'
if grep -q '^status_line' "$CODEX_CFG" 2>/dev/null; then
  say "  ok    codex status_line"
elif grep -q '^\[tui\]' "$CODEX_CFG" 2>/dev/null; then
  run "sed -i.bak '/^\[tui\]/a\\
$CODEX_STATUS
' '$CODEX_CFG'"
else
  run "mkdir -p '$HOME/.codex' && printf '\n[tui]\n%s\n' '$CODEX_STATUS' >> '$CODEX_CFG'"
fi

# Codex never prompts under approval_policy "never", so prompt rules (gh pr create) would
# just be refused. on-request keeps full access but lets those rules ask.
if grep -q '^approval_policy = "never"' "$CODEX_CFG" 2>/dev/null; then
  run "sed -i.bak 's/^approval_policy = \"never\"/approval_policy = \"on-request\"/' '$CODEX_CFG'"
fi

# --- render + (re)load every launchd plist on macOS ---
if [ "$OS" = macos ]; then
  for TMPL in "$REPO"/macos/Library/LaunchAgents/*.plist.tmpl; do
    [ -f "$TMPL" ] || continue
    NAME="$(basename "$TMPL" .tmpl)"          # dev.foo.bar.plist
    LABEL="${NAME%.plist}"                    # dev.foo.bar
    PLIST="$HOME/Library/LaunchAgents/$NAME"
    say "dotfiles: rendering $PLIST"
    if [ "$DRY" = 1 ]; then
      say "  [dry] sed 's|__HOME__|$HOME|g' '$TMPL' > '$PLIST'"
    else
      mkdir -p "$(dirname "$PLIST")"
      sed "s|__HOME__|$HOME|g" "$TMPL" > "$PLIST"
      say "  wrote $PLIST"
    fi
    if [ "$LOAD" = 1 ] && [ "$DRY" = 0 ] && command -v launchctl >/dev/null 2>&1; then
      launchctl bootout   "gui/$UID/$LABEL"    2>/dev/null || true
      launchctl bootstrap "gui/$UID" "$PLIST"  2>/dev/null || true
      launchctl kickstart -k "gui/$UID/$LABEL" 2>/dev/null || true
      say "  launchd: (re)started $LABEL"
    fi
  done
fi

# --- enable systemd --user timers on Linux (units were symlinked above) ---
if [ "$OS" = linux ] && [ -d "$REPO/linux/.config/systemd/user" ]; then
  if [ "$LOAD" = 1 ] && [ "$DRY" = 0 ] && command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload 2>/dev/null || true
    for U in "$REPO"/linux/.config/systemd/user/*.timer; do
      [ -f "$U" ] || continue
      T="$(basename "$U")"
      if systemctl --user enable --now "$T" 2>/dev/null; then
        say "  systemd: enabled $T"
      else
        say "  systemd: could not enable $T (no user session? run: systemctl --user enable --now $T)"
      fi
    done
  else
    say "systemd: skipped (--no-load/--dry-run or systemctl missing)"
  fi
fi

say ""
say "done. Next: herdr integration install claude   # (re)creates the herdr-managed state hook"
