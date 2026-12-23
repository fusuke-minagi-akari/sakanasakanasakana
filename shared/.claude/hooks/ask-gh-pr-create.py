#!/usr/bin/env python3
# gh pr create は実行してよいが、毎回 user に確認する (bypassPermissions でも出す)
import json, re, sys
cmd = json.load(sys.stdin).get("tool_input", {}).get("command", "")
if re.search(r"\bgh\s+pr\s+create\b", cmd):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": "gh pr create: PR を作ってよいか確認"}}))
