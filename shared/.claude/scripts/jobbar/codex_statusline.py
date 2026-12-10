"""Codex statusline provider (MCP over stdio): stock fields + the `jobbar` progress line.
Based on ~/.codex/skills/.system/create-statusline/assets/statusline.py."""

import json
import os
import subprocess
import sys
import time

JOBS = os.environ.get("JOBBAR_DIR") or os.path.expanduser("~/.cache/jobbar")


URI = "ui://jobbar/footer"
TOOL = {
    "name": "statusline",
    "title": "jobbar (model, limits, job progress)",
    "description": "Show the current model and agent state in the Codex footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}
    },
}


def _sh(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=1).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _job_row(tid):
    """Same look as render.sh (Claude side): green eighth-block fill on a gray track."""
    if not tid or not tid.replace("-", "").replace("_", "").isalnum():
        return None
    try:
        with open(os.path.join(JOBS, tid + ".json")) as fh:
            job = json.load(fh)
        total = int(job["total"])
        done = min(int(job["done"]), total)
        assert total > 0 and done >= 0
    except (OSError, ValueError, KeyError, TypeError, AssertionError):
        return None
    width = 10
    eighths = done * width * 8 // total
    bar = "█" * (eighths // 8)
    if len(bar) < width:
        bar += " ▏▎▍▌▋▊▉"[eighths % 8]
    bar = bar.ljust(width)
    age = (time.time() - job.get("updated", time.time())) // 60
    tail = f"{done}/{total} {done * 100 // total}%" + (f" · {age:.0f}m ago" if age >= 2 else "")
    return {"type": "row", "props": {"gap": 1}, "children": [
        {"type": "text", "children": [f"▶ {str(job.get('summary', ''))[:60]}"]},
        {"type": "row", "props": {"gap": 0, "background": "#444444"},
         "children": [{"type": "text", "props": {"color": "green", "preserveWhitespace": True}, "children": [bar]}]},
        {"type": "text", "children": [tail]},
    ]}


def render(state):
    # A failed read can stop Codex's footer until reselected in /statusline, so never raise.
    try:
        return _render(state)
    except Exception:
        return "jobbar: bad snapshot"


def _render(state):
    """Codex footer: model · context · limits · branch, plus this thread's jobbar line."""
    thread = state.get("thread", {})
    model = thread.get("model", {})
    name = model.get("display_name") or "Codex"
    if model.get("reasoning_level"):
        name += " " + model["reasoning_level"]
    items = [{"type": "text", "props": {"color": "status-model"}, "children": [name]}]
    used = thread.get("usage", {}).get("context", {}).get("used_percentage")
    if used is not None:
        items.append({"type": "text", "props": {"color": "status-usage"}, "children": [f"Context {used:.0f}% used"]})
    for snap in state.get("account", {}).get("rate_limits", [])[:1]:
        for win in (snap.get("primary_limit"), snap.get("secondary_limit")):
            if win and isinstance(win.get("used_percent"), (int, float)):
                # label by window length, not slot: codex can put the weekly window in primary_limit
                mins = win.get("window_minutes") or 0
                label = "weekly" if mins >= 1440 * 7 else f"{mins // 60}h" if mins else "limit"
                items.append({"type": "text", "props": {"color": "status-limit"},
                              "children": [f"{label} {100 - win['used_percent']:.0f}% left"]})
    cwd = thread.get("workspace", {}).get("cwd")
    branch = cwd and _sh("git", "-C", cwd, "branch", "--show-current")
    if branch:
        items.append({"type": "text", "props": {"color": "status-branch"}, "children": [branch]})
    rows = [{"type": "row", "props": {"gap": 2, "wrap": "wrap"}, "children": items}]
    job = _job_row(thread.get("id"))
    if job:
        rows.append(job)
    return {"type": "col", "props": {"gap": 0}, "children": rows}


def respond(method, params):
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "jobbar", "version": "1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {
            "content": [{"type": "text", "text": f"The statusline resource is {URI}."}]
        }
    if method == "resources/list":
        return {
            "resources": [
                {"name": "footer", "uri": URI, "mimeType": "application/json"}
            ]
        }
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Unknown resource URI")
        state = params.get("_meta", {}).get("com.openai/codex-statusline-state", {})
        return {
            "contents": [
                {
                    "uri": URI,
                    "mimeType": "application/json",
                    "text": json.dumps(render(state), ensure_ascii=False),
                }
            ]
        }
    raise KeyError(method)


def main():
    for line in sys.stdin.buffer:
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(
                request.get("method"), str
            ):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
            else:
                reply["id"] = request["id"]
                reply["result"] = respond(request["method"], request.get("params", {}))
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
