#!/usr/bin/env python3
"""Pick a recent Claude/Codex session and continue it on a|c (Claude accounts) or x (Codex).

usage: swap.py a|c|x [extra args for the target CLI]
  claude -> claude : real `claude --resume` (shared transcripts, see claude-c.sh)
  codex  -> codex  : real `codex resume`
  cross-tool       : transcript rendered to ~/.claude/handoffs/<id>.md, target started with a prompt to read it
"""
import glob, json, os, shutil, sys, time, unicodedata

HOME = os.path.expanduser("~")
HANDOFFS = f"{HOME}/.claude/handoffs"
MAX_CHARS = 150_000  # ponytail: keeps the tail only; add summarisation if handoffs lose too much early context


def lines(path):
    with open(path, errors="replace") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                pass


def noise(text):
    t = text.lstrip()
    return not t or t.startswith(("<system-reminder", "<local-command", "<command-", "# AGENTS.md", "<environment_context", "<user_instructions", "<turn_aborted",
                                "<skill", "<codex_internal_context", "<recommended_plugins", "<task-notification", "[Request interrupted"))


def claude_info(path):
    title = first = cwd = None
    for d in lines(path):
        cwd = cwd or d.get("cwd")
        if d.get("aiTitle"):
            title = d["aiTitle"]
        elif first is None and d.get("type") == "user" and not d.get("isMeta"):
            c = d["message"]["content"]
            t = c if isinstance(c, str) else " ".join(x.get("text", "") for x in c if x.get("type") == "text")
            if not noise(t):
                first = t.strip().replace("\n", " ")[:70]
    return title or first, cwd


def codex_titles():
    """Codex's auto-generated session titles (thread_name), by session id."""
    index = f"{HOME}/.codex/session_index.jsonl"
    if not os.path.exists(index):
        return {}
    return {d["id"]: d["thread_name"] for d in lines(index) if d.get("thread_name") and d.get("id")}


def codex_info(path, titles={}):
    title = titles.get(os.path.basename(path).removesuffix(".jsonl")[-36:])
    cwd = None
    for d in lines(path):
        p = d.get("payload") or {}
        if d.get("type") == "session_meta":
            if isinstance(p.get("source"), dict) and "subagent" in p["source"]:
                return None, None  # sub-agent thread: not listed
            cwd = p.get("cwd")
            if title:
                return title, cwd
        elif p.get("type") == "message" and p.get("role") == "user":
            t = " ".join(c.get("text", "") for c in p.get("content", []))
            if not noise(t):
                return t.strip().replace("\n", " ")[:70], cwd
    return title or "(untitled)", cwd


def live_claude_ids():
    ids = set()
    for f in glob.glob(f"{HOME}/.claude/sessions/*.json"):
        try:
            d = json.load(open(f))
            os.kill(d["pid"], 0)
            ids.add(d["sessionId"])
        except (OSError, ValueError, KeyError):
            pass
    return ids


def claude_render(path):
    out = []
    for d in lines(path):
        if d.get("type") not in ("user", "assistant") or d.get("isMeta"):
            continue
        content = d["message"]["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for c in content:
            if c.get("type") == "text" and not noise(c["text"]):
                out.append(f"## {d['type']}\n{c['text'].strip()}")
            elif c.get("type") == "tool_use":
                out.append(f"→ {c['name']}: {json.dumps(c['input'], ensure_ascii=False)[:300]}")
    return out


def codex_render(path):
    out = []
    for d in lines(path):
        p = d.get("payload") or {}
        if d.get("type") != "response_item":
            continue
        if p.get("type") == "message" and p.get("role") in ("user", "assistant"):
            t = "\n".join(c.get("text", "") for c in p.get("content", []))
            if not noise(t):
                out.append(f"## {p['role']}\n{t.strip()}")
        elif p.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
            arg = str(p.get("arguments") or p.get("input") or p.get("action") or "")
            if '"sleep' in arg or "sleep " in arg[:40] or "wait" in p.get("name", ""):
                continue
            out.append(f"→ {p.get('name', p['type'])}: {str(arg)[:300]}")
    return out


COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
TARGETS = {"a": "Claude (account a)", "c": "Claude (account c)", "x": "Codex"}


def paint(code, text):
    return f"\033[{code}m{text}\033[0m" if COLOR else text


def ago(t):
    s = time.time() - t
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "now"


def fit(text, width):
    """Cut text to `width` terminal columns (CJK characters take two)."""
    cw = lambda ch: 2 if unicodedata.east_asian_width(ch) in "WF" else 1
    if sum(map(cw, text)) <= width:
        return text
    out, used = "", 0
    for ch in text:
        if used + cw(ch) > width - 1:
            break
        out, used = out + ch, used + cw(ch)
    return out + "…"


def main():
    target = sys.argv[1] if len(sys.argv) > 1 else "a"
    extra = sys.argv[2:]
    if target == "b":
        target = "c"
    if target not in "acx" or len(target) != 1:
        sys.exit("usage: swap a|c|x")

    files = [(p, "claude") for p in glob.glob(f"{HOME}/.claude/projects/*/*.jsonl")]
    files += [(p, "codex") for p in glob.glob(f"{HOME}/.codex/sessions/*/*/*/*.jsonl")]
    files.sort(key=lambda f: os.path.getmtime(f[0]), reverse=True)
    live = live_claude_ids()
    ctitles = codex_titles()

    rows = []
    for p, kind in files:
        if len(rows) == 20:
            break
        title, cwd = claude_info(p) if kind == "claude" else codex_info(p, ctitles)
        if kind == "codex" and title is None:
            continue
        sid = os.path.basename(p).removesuffix(".jsonl")[-36:]  # codex: rollout-<ts>-<uuid>
        rows.append((p, kind, cwd or HOME, sid, title or "(untitled)", os.path.getmtime(p)))

    cols = shutil.get_terminal_size().columns
    print(paint("1", f"Continue a session in {TARGETS[target]}"))
    print(paint("2", f"  #  {'last active':<11}   tool    session"))
    for i, (p, kind, cwd, sid, title, mtime) in enumerate(rows, 1):
        live_mark = paint("32", "●") if sid in live else " "
        tool = paint("38;5;208" if kind == "claude" else "36", f"{kind:<6}")
        where = "" if cwd == HOME else "  " + cwd.replace(HOME, "~")
        room = cols - 29
        name = fit(title, max(room - len(where), 20))
        where = paint("2", fit(where, max(room - len(name), 0))) if where else ""
        print(f" {i:>2}  {ago(mtime):<11} {live_mark} {tool}  {name}{where}")
    if any(r[3] in live for r in rows):
        print(paint("2", "  ● still open in another Claude window; resuming it directly asks first"))
    try:
        ans = input(f"Pick 1-{len(rows)} (Enter = 1, q = quit): ").strip() or "1"
        if ans.lower() == "q":
            sys.exit(0)
        n = int(ans)
        assert 1 <= n <= len(rows)
    except (ValueError, AssertionError):
        sys.exit("no such row")
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(130)
    path, kind, cwd, sid = rows[n - 1][:4]
    if not os.path.isdir(cwd):
        print(f"warning: {cwd} is gone, starting in ~", flush=True)
        cwd = HOME
    os.chdir(cwd)
    if kind == "claude" and target != "x" and sid in live:
        try:
            ok = input(paint("33", "That session is still open elsewhere; resuming it twice corrupts the transcript. Continue anyway? [y/N] "))
        except (EOFError, KeyboardInterrupt):
            ok = ""
        if ok.strip().lower() != "y":
            sys.exit(1)

    env = os.environ.copy()
    env.pop("CLAUDE_CONFIG_DIR", None)
    if target == "c":
        env["CLAUDE_CONFIG_DIR"] = f"{HOME}/.claude-c"

    if kind == "claude" and target != "x":
        os.execvpe("claude", ["claude", "--resume", sid, *extra], env)
    if kind == "codex" and target == "x":
        os.execvpe("codex", ["codex", "resume", sid, *extra], env)

    tool = "codex" if target == "x" else "claude"
    if not shutil.which(tool):
        sys.exit(f"{tool} is not installed on this machine")
    body = "\n\n".join((claude_render if kind == "claude" else codex_render)(path))
    if not body:
        sys.exit("nothing to hand off: transcript has no readable messages")
    if len(body) > MAX_CHARS:
        body = "…(earlier part truncated)…\n\n" + body[-MAX_CHARS:]
    os.makedirs(HANDOFFS, exist_ok=True)
    out = f"{HANDOFFS}/{kind}-{sid}.md"
    with open(out, "w") as f:
        f.write(f"# Handoff from {kind} session {sid}\ncwd: {cwd}\nsource: {path}\n\n{body}\n")
    prompt = (f"You are taking over a session that was running in {kind}. Its transcript (user/assistant text and tool calls, "
              f"tool outputs omitted) is at {out}. Read it, then tell me in 3-5 lines where we left off and what's next, "
              f"and wait for my go before acting.")
    print(f"handoff: {out} ({len(body):,} chars)", flush=True)
    os.execvpe(tool, [tool, *extra, "--", prompt], env)


if __name__ == "__main__":
    main()
