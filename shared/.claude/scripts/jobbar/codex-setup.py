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
except ImportError:  # Python < 3.11
    sys.exit("codex: skipped (needs python3 >= 3.11 for tomllib)")

path = os.path.expanduser("~/.codex/config.toml")
script = os.path.expanduser("~/.claude/scripts/jobbar/codex_statusline.py")
orig = text = open(path).read() if os.path.exists(path) else ""
conf = tomllib.loads(text)


def ensure_key(text, table, line):
    """Put `line` right under `[table]`, creating the table at the end if missing."""
    m = re.search(rf"^\[{re.escape(table)}\]\s*$", text, re.M)
    if not m:
        return text.rstrip("\n") + f"\n\n[{table}]\n{line}\n"
    return text[:m.end()] + f"\n{line}" + text[m.end():]


tui = conf.get("tui", {})
if "status_line" not in tui:
    text = ensure_key(text, "tui", 'status_line = ["model-with-reasoning", "context-used", "five-hour-limit", '
                                   '"weekly-limit", "git-branch"]')
if "status_line_provider" not in tui:
    text = ensure_key(text, "tui", 'status_line_provider = { server = "jobbar", tool = "statusline" }')
if "jobbar" not in conf.get("mcp_servers", {}):
    text = text.rstrip("\n") + f'\n\n[mcp_servers.jobbar]\ncommand = "python3"\nargs = ["-u", "{script}"]\n'
if "tui_extensions_statusline" not in conf.get("features", {}):
    text = ensure_key(text, "features", "tui_extensions_statusline = true")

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
