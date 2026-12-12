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


def key(name):
    return rf"^[ \t]*{name}[ \t]*="


def header(table):
    return rf"^[ \t]*\[[ \t]*{re.escape(table)}[ \t]*\][ \t]*(#.*)?$"


# Layouts these text edits can't handle safely (dotted `tui.x = ...`,
# inline `tui = {...}`) are left alone rather than risk a file Codex can't read.
if has(r"^[ \t]*(tui|features|mcp_servers)[ \t]*[.=]"):
    sys.exit("codex: skipped (config uses dotted/inline tables; add the jobbar settings by hand)")


def ensure_key(text, table, line):
    """Put `line` right under `[table]`, creating the table at the end if missing."""
    m = re.search(header(table), text, re.M)
    if not m:
        return text.rstrip("\n") + f"\n\n[{table}]\n{line}\n"
    return text[:m.end()] + f"\n{line}" + text[m.end():]


if not has(key("status_line")):
    text = ensure_key(text, "tui", 'status_line = ["model-with-reasoning", "context-used", "five-hour-limit", '
                                   '"weekly-limit", "git-branch"]')
if not has(key("status_line_provider")):
    text = ensure_key(text, "tui", 'status_line_provider = { server = "jobbar", tool = "statusline" }')
if not has(header("mcp_servers.jobbar")):
    text = text.rstrip("\n") + f'\n\n[mcp_servers.jobbar]\ncommand = "python3"\nargs = ["-u", "{script}"]\n'
if not has(key("tui_extensions_statusline")):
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
