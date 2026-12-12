#!/usr/bin/env python3
"""Point this machine's Codex footer at the jobbar statusline provider (idempotent).

~/.codex/config.toml is per machine (trust entries, hook hashes), so it is not in the dotfiles;
this adds only the three settings jobbar needs and leaves everything else as it is.
"""

import os
import re
import sys

try:
    import tomllib
except ImportError:  # Python < 3.11 (e.g. Ubuntu 22.04): text checks only, no parse check
    tomllib = None

path = os.path.expanduser("~/.codex/config.toml")
script = os.path.expanduser("~/.claude/scripts/jobbar/codex_statusline.py")
orig = text = open(path).read() if os.path.exists(path) else ""


def has(pattern):
    return re.search(pattern, text, re.M) is not None


def ensure_key(text, table, line):
    """Put `line` right under `[table]`, creating the table at the end if missing."""
    m = re.search(rf"^\[{re.escape(table)}\]\s*$", text, re.M)
    if not m:
        return text.rstrip("\n") + f"\n\n[{table}]\n{line}\n"
    return text[:m.end()] + f"\n{line}" + text[m.end():]


if not has(r"^status_line\s*="):
    text = ensure_key(text, "tui", 'status_line = ["model-with-reasoning", "context-used", "five-hour-limit", '
                                   '"weekly-limit", "git-branch"]')
if not has(r"^status_line_provider\s*="):
    text = ensure_key(text, "tui", 'status_line_provider = { server = "jobbar", tool = "statusline" }')
if not has(r"^\[mcp_servers\.jobbar\]"):
    text = text.rstrip("\n") + f'\n\n[mcp_servers.jobbar]\ncommand = "python3"\nargs = ["-u", "{script}"]\n'
if not has(r"^tui_extensions_statusline\s*="):
    text = ensure_key(text, "features", "tui_extensions_statusline = true")

if tomllib:
    tomllib.loads(text)  # never write a file Codex can't parse
if text != orig:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".jobbar-tmp"
    with open(tmp, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    print("codex: jobbar footer configured")
else:
    print("codex: already configured")
sys.exit(0)
