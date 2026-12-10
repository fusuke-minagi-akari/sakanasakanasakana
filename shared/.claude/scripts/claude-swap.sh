#!/usr/bin/env bash
# target of the swap-a / swap-c aliases (claude-c.sh adds them); all logic is in swap.py
exec python3 "$HOME/.claude/scripts/swap.py" "$@"
