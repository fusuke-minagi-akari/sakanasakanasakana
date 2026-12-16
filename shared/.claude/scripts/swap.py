#!/usr/bin/env python3
"""Pick any Claude/Codex session and continue it on a|c|c2… (Claude accounts: claude, claude-c, claude-c2…) or x (Codex).

usage: swap.py a|c|c2|x [extra args for the target CLI]   (aliases: swap-a, swap-c, swap-c2, swap-x)
  claude -> claude : real `claude --resume` (shared transcripts, see claude-c.sh)
  codex  -> codex  : real `codex resume`
  cross-tool       : transcript rendered to ~/.claude/handoffs/<tool>-<id>.md, target started with a prompt to read it

The list covers every session, newest first, 20 per page. Names are each tool's automatic title
(Claude aiTitle, Codex thread_name), else the first user message. "last ran in" is claude / claude-c / claude-c2 / codex:
the running process's account for open sessions, else the transcript's last accountUuid.
At the prompt: number = open, Enter = next page, words = search title/folder/account ("/3396" for numbers),
* = all, q = quit. ● = still open in another Claude window; resuming it directly asks first.
"""
import glob, json, mmap, os, re, shutil, subprocess, sys, time, unicodedata

sys.dont_write_bytecode = True  # this dir is the dotfiles checkout; a .pyc would get linked into $HOME by install.sh
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import acct_pick as ap  # one place that knows the account list (claude + ~/.claude-c*)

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


def claude_accounts():
    """accountUuid -> the command that runs that account."""
    names = {}
    for cmd in ap.accounts():
        f = f"{HOME}/.claude.json" if cmd == "claude" else f"{HOME}/.{cmd}/.claude.json"
        try:
            names[json.load(open(f))["oauthAccount"]["accountUuid"]] = cmd
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return names


def claude_info(path):
    """(title, cwd, accountUuid the session last ran under), found by byte search: full JSON parsing of every
    transcript is ~10s, this is well under a second."""
    try:
        with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            def value(pattern, last=True):
                i = (m.rfind if last else m.find)(pattern)
                if i < 0:
                    return None
                quote = i + len(pattern) - 1  # opening quote of the value
                raw = m[quote:quote + 4000].decode(errors="replace")
                try:
                    return json.JSONDecoder().raw_decode(raw)[0]
                except ValueError:
                    return None
            title = value(b'"aiTitle":"')
            cwd = value(b'"cwd":"', last=False)
            acct = value(b'"type":"session-owner","accountUuid":"')  # other records' accountUuid can lag behind
    except (OSError, ValueError):  # empty file
        return None, None, None
    if title:
        title = " ".join(title.split())
    else:  # no automatic title: first real user message
        for d in lines(path):
            if d.get("type") == "user" and not d.get("isMeta"):
                c = d["message"]["content"]
                t = c if isinstance(c, str) else " ".join(x.get("text", "") for x in c if x.get("type") == "text")
                if not noise(t):
                    title = t.strip().replace("\n", " ")[:70]
                    break
    return title, cwd, acct


def codex_titles():
    """Codex's auto-generated session titles (thread_name), by session id."""
    index = f"{HOME}/.codex/session_index.jsonl"
    if not os.path.exists(index):
        return {}
    return {d["id"]: d["thread_name"] for d in lines(index) if d.get("thread_name") and d.get("id")}


def codex_info(path, titles):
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
    """sessionId -> command of the account its running process uses."""
    ids = {}
    for f in glob.glob(f"{HOME}/.claude/sessions/*.json"):
        try:
            d = json.load(open(f))
            os.kill(d["pid"], 0)
        except (OSError, ValueError, KeyError):
            continue
        try:
            env = open(f"/proc/{d['pid']}/environ", "rb").read().decode(errors="replace")
        except OSError:  # macOS: no /proc
            env = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(d["pid"])], capture_output=True, text=True).stdout
        m = re.search(r"(?:^|\s|\0)CLAUDE_CONFIG_DIR=([^\s\0]*)", env)
        ids[d["sessionId"]] = ap.acct_of_dir(m.group(1) if m else "")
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
            out.append(f"→ {p.get('name', p['type'])}: {arg[:300]}")
    return out


COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
PAGE = 20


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
    if target == "b":  # old swap-c alias
        target = "c"
    targets = {ap.letter(a): a for a in ap.accounts()} | {"x": "codex"}  # a -> claude, c -> claude-c, c2 -> claude-c2
    if target not in targets:
        sys.exit(f"usage: swap {'|'.join(targets)}  (a Claude account must be logged in to be listed)")

    files = [(p, "claude") for p in glob.glob(f"{HOME}/.claude/projects/*/*.jsonl")]
    files += [(p, "codex") for p in glob.glob(f"{HOME}/.codex/sessions/*/*/*/*.jsonl")]
    mtime = {}
    for p, _ in files:
        try:
            mtime[p] = os.path.getmtime(p)
        except OSError:  # deleted while listing
            pass
    files = sorted((f for f in files if f[0] in mtime), key=lambda f: mtime[f[0]], reverse=True)
    live = live_claude_ids()
    ctitles = codex_titles()
    accounts = claude_accounts()

    rows = []
    for p, kind in files:
        sid = os.path.basename(p).removesuffix(".jsonl")[-36:]  # codex: rollout-<ts>-<uuid>
        if kind == "claude":
            title, cwd, acct = claude_info(p)
            label = live.get(sid) or accounts.get(acct, "claude (?)")
        else:
            title, cwd = codex_info(p, ctitles)
            label = "codex"
            if title is None:
                continue
        rows.append((p, kind, cwd or HOME, sid, title or "(untitled)", mtime[p], label))

    cols = shutil.get_terminal_size().columns

    def show(view, first):
        for i in range(first, min(first + PAGE, len(view))):
            p, kind, cwd, sid, title, mtime, label = view[i]
            live_mark = paint("32", "●") if sid in live else " "
            tool = paint({"claude": "38;5;208", "claude-c": "35", "claude-c2": "34", "codex": "36"}.get(label, "2"), f"{label:<11}")
            where = "" if cwd == HOME else "  " + cwd.replace(HOME, "~")
            room = cols - 35
            name = fit(title, max(room - min(len(where), room // 3), 20))  # the title wins over the folder
            where = paint("2", fit(where, max(room - len(name), 0))) if where else ""
            print(f" {i + 1:>3}  {ago(mtime):<11} {live_mark} {tool} {name}{where}")
        print(paint("2", f"  showing {first + 1}-{min(first + PAGE, len(view))} of {len(view)}"
                         + ("  ·  ● = open in another Claude window" if any(r[3] in live for r in view) else "")
                         + ("  ·  (?) = account not recorded (older Claude)" if any(r[6] == "claude (?)" for r in view) else "")))

    print(paint("1", f"Continue a session in {'Codex' if target == 'x' else f'Claude (account {target}: {targets[target]})'}"))
    print(paint("2", f"   #  {'last active':<11}   {'last ran in':<11} session"))
    view, first = rows, 0
    show(view, first)
    while True:
        try:
            ans = input("Number = open · Enter = more · words = search · * = all · q = quit: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(130)
        if ans.lower() == "q":
            sys.exit(0)
        if ans.isdigit():
            if 1 <= int(ans) <= len(view):
                break
            print("no such row")
        elif ans == "":
            if first + PAGE >= len(view):
                print(paint("2", "  (end of list)"))
                continue
            first += PAGE
            show(view, first)
        else:
            words = ans.lstrip("/").lower().split()  # "/3396" searches for a number
            hits = rows if ans == "*" else [r for r in rows if all(w in f"{r[4]} {r[2].replace(HOME, '~')} {r[6]}".lower() for w in words)]
            if not hits:
                print(paint("2", "  no match"))
                continue
            view, first = hits, 0
            show(view, first)
    path, kind, cwd, sid = view[int(ans) - 1][:4]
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

    env = ap.acct_env(targets[target]) if target != "x" else {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}

    tool = "codex" if target == "x" else "claude"
    if not shutil.which(tool):
        sys.exit(f"{tool} is not installed on this machine")
    if kind == "claude" and target != "x":
        os.execvpe("claude", ["claude", "--resume", sid, *extra], env)
    if kind == "codex" and target == "x":
        os.execvpe("codex", ["codex", "resume", sid, *extra], env)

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
    try:
        main()
    except KeyboardInterrupt:  # Ctrl-C while the list is loading
        print()
        sys.exit(130)
