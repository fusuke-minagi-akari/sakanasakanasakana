#!/usr/bin/env python3
"""Rerun Claude (claude / claude-c) and Codex sessions that stopped at a rate / usage limit, once it has reset.

usage: rl_resume.py tick [--dry]   launchd (dev.fu.rl-resume) every 2 min; --dry: only print what it would do
       rl_resume.py hook           Claude StopFailure hook: remember which account the failed session runs on
       rl_resume.py status         sessions waiting now + last log lines

Finds stuck sessions from the transcripts themselves (not from the hook), so it also catches limits hit while
this machine slept, `-p` runs, subagent-free headless jobs and Codex:
  Claude: last conversation entry is the synthetic API error with error "rate_limit" (or a 529 overload).
          Reset time = its quotaLimits.resetsAt.
  Codex:  last turn ended with task_complete.error.codex_error_info like usage_limit_exceeded.
          Reset time = the newest rate_limits window at 100%; none known -> backoff.
Once reset + grace has passed (Claude's own "continue automatically at <reset>" gets 5 min to fire first):
  live interactive in a herdr pane, prompt empty, not focused -> types "continue" there
  process gone, interactive    -> new herdr tab: resume the session, then "continue"
                                  (no herdr server -> headless `-p --resume`)
  process gone, headless (-p / codex exec) -> `claude -p --resume <id> continue` / `codex exec resume <id> continue`
Headless runs are rerun unless launched with RL_RESUME=0 (extra flags for the rerun: RL_RESUME_ARGS).
Each session is retried with backoff (15 min doubling, cap 4 h), MAX_TRIES consecutive times, only within
HORIZON of the error. A successful turn clears it. At most PER_TICK actions per run (each resume re-reads a
whole context). Skip for good: a line in SKIP_FILE with a session id, or `cwd:<path>` for everything under a
directory (the only opt-out for `codex exec`, which has no hook).
"""
import calendar, fcntl, glob, json, os, re, shlex, subprocess, sys, time

sys.dont_write_bytecode = True  # this dir is a dotfiles checkout: install.sh would link stray .pyc files into $HOME
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import acct_pick as ap  # herdr pane helpers shared with /balance

HOME = os.path.expanduser("~")
DIR = f"{HOME}/.claude/cache/rl-resume"
STATE, ACCTS, LOG, SKIP_FILE = f"{DIR}/state.json", f"{DIR}/hook", f"{DIR}/log", f"{DIR}/skip"
SCAN_CACHE = f"{DIR}/scan-cache-v3.json"  # bump when the cached fields change
HORIZON = 8 * 86400      # weekly limits reset up to 7 days after the hit
GRACE_LIVE, GRACE = 300, 60
MAX_TRIES, PER_TICK = 8, 3
NUDGE = "continue"
CLAUDE_ERRORS = ("rate_limit",)
AUTO_ARMED = re.compile(r"[Cc]ontinu\w* automatically")  # Claude's own wait is armed ("…at 5:50pm" / "…in 3h")
CODEX_ERRORS = re.compile(r"usage_limit|rate_limit|quota|overload|capacity", re.I)


def log(msg):
    line = time.strftime("%m-%d %H:%M:%S ") + msg
    if sys.stdout.isatty():  # under launchd stdout is launchd.out: don't write every line twice
        print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def jload(path, default):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return default


def jsave(path, d):
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, path)


def notify(msg):
    try:
        subprocess.run(["osascript", "-e", f"display notification {json.dumps(msg)} with title \"rl-resume\""],
                       capture_output=True, timeout=10)
    except Exception:
        pass


def iso(ts):
    return float(calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))) if ts else 0.0  # UTC


def tail_lines(path, size=512 * 1024):
    with open(path, "rb") as f:
        f.seek(0, 2)
        n = f.tell()
        f.seek(max(0, n - size))
        data = f.read().decode("utf-8", "replace").splitlines()
    return data[1:] if n > size else data  # first line may be cut


# ---------- Claude ----------

def local_command(d):
    """a slash command typed after the error (/usage, /rate-limit-options...) is not a new turn."""
    c = (d.get("message") or {}).get("content")
    return d.get("isMeta") or (d.get("type") == "user" and isinstance(c, str)
                               and c.lstrip().startswith(("<local-command", "<command-name>", "<command-message>")))


def claude_stuck(path):
    """dict for a session whose last conversation entry is a rate-limit API error, else None."""
    last, entry = None, "cli"
    for size in (512 * 1024, 1 << 40):
        for l in tail_lines(path, size):
            if '"type":"user"' not in l and '"type":"assistant"' not in l:
                continue
            try:
                d = json.loads(l)
            except ValueError:
                continue
            if d.get("type") in ("user", "assistant") and not d.get("isSidechain") and not local_command(d):
                last, entry = d, d.get("entrypoint") or entry
        if last:
            break
    if not last or last.get("type") != "assistant" or not last.get("isApiErrorMessage"):
        return None
    text = "".join(c.get("text", "") for c in (last.get("message") or {}).get("content") or [] if isinstance(c, dict))
    if last.get("error") not in CLAUDE_ERRORS and not (last.get("error") == "server_error" and "verload" in text):
        return None
    q = last.get("quotaLimits") or ((last.get("apiErrorParams") or {}).get("rate_limit_info")) or {}
    return {"kind": "claude", "id": last.get("sessionId") or os.path.basename(path)[:-6], "err": last.get("uuid"),
            "at": iso(last.get("timestamp")), "reset": q.get("resetsAt"), "cwd": last.get("cwd") or HOME,
            "headless": entry != "cli", "entry": entry, "text": text[:120]}


def claude_live(sid):
    """session file dict of a running process for this session id (interactive or -p), else None."""
    for f in glob.glob(f"{HOME}/.claude/sessions/*.json"):
        d = jload(f, {})
        if d.get("sessionId") == sid and isinstance(d.get("pid"), int) and ap.alive(d["pid"]) \
                and "claude" in ap.sh("ps", "-o", "command=", "-p", str(d["pid"])).stdout:  # pid not reused
            return d
    return None


def claude_acct(s, live):
    if live:
        return ap.env_acct(live["pid"])
    rec = hook_rec(s["id"])
    if rec.get("acct"):
        return rec["acct"]
    for a in ("claude", "claude-c"):  # the account whose cached window resets when this error said
        for w in ((ap.load(a) or {}).get("rate_limits") or {}).values():
            if s["reset"] and abs((w.get("resets_at") or 0) - s["reset"]) <= 600:
                return a
    return "claude"


def claude_env(acct):
    env = dict(os.environ)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if acct == "claude-c":
        env["CLAUDE_CONFIG_DIR"] = f"{HOME}/.claude-c"
    return env


def act_claude(s, dry):
    live = claude_live(s["id"])
    acct = claude_acct(s, live)
    if live and live.get("kind") != "interactive":
        return "wait: a headless run of it is still going"
    if live:
        pane = ap.pane_sessions({s["id"]: live}).get(s["id"])
        if not pane:
            return "NEEDS ATTENTION: stuck in a terminal outside herdr; type 'continue' there"
        p = pane["pane_id"]
        if jload(f"{HOME}/.claude/sessions/{live['pid']}.json", {}).get("status") not in ("idle", "shell", None):  # shell = idle, a background shell is running
            return "wait: busy"
        if ap.prompt_text(p) != "" or ap.focused(p):
            return "wait: prompt has text / you're in that pane"
        if not dry:
            ap.sh("herdr", "pane", "run", p, NUDGE)
        return f"continued in pane {p}"
    cwd = s["cwd"] if os.path.isdir(s["cwd"]) else HOME
    envp = f"CLAUDE_CONFIG_DIR={shlex.quote(HOME + '/.claude-c')}" if acct == "claude-c" else "env -u CLAUDE_CONFIG_DIR"
    if not s["headless"]:
        if herdr_up():
            cmd = f"cd {shlex.quote(cwd)} && {envp} claude --resume {s['id']}"
            if dry:
                return f"would open a herdr tab: {cmd}"
            return revive_in_tab(cmd, cwd, lambda p: ap.finish(p, acct, cmd))
        if s["now"] < max(s["due"], BOOT) + 1800:
            return "wait: herdr isn't running (after a reboot it may still be starting)"
        # still no herdr after 30 min: keep the work going headless rather than not at all
    rec = hook_rec(s["id"])
    if rec.get("optout"):  # launched with RL_RESUME=0: its caller retries on its own
        return f"NOTICE: headless run stopped at a limit; launched with RL_RESUME=0, so not rerun"
    # the original flags aren't recorded anywhere; permissions and model come from settings.json, anything else
    # from RL_RESUME_ARGS set at launch
    argv = ["claude", "-p", *shlex.split(rec.get("args", "")), "--resume", s["id"], NUDGE]
    if dry:
        return f"would run headless: {' '.join(map(shlex.quote, argv))}"
    spawn(argv, cwd, claude_env(acct), s["id"])
    return f"resumed headless on {acct} (output: {DIR}/run-{s['id'][:8]}.log)"


# ---------- Codex ----------

def codex_stuck(path):
    last_turn, rl = None, None
    with open(path, errors="replace") as f:
        meta = (json.loads(f.readline()).get("payload") or {})  # session_meta is always line 1
    for l in tail_lines(path, 4 << 20):
        if re.search(r'"type":"(task_started|task_complete|turn_aborted)"', l):
            last_turn = json.loads(l)
        elif '"rate_limits"' in l:
            rl = l
    p = (last_turn or {}).get("payload") or {}
    err = p.get("error") or {}
    if not meta or p.get("type") != "task_complete" or not CODEX_ERRORS.search(str(err.get("codex_error_info", ""))):
        return None
    reset = None
    if rl:
        r = (json.loads(rl).get("payload") or {}).get("rate_limits") or {}
        full = [w.get("resets_at") for w in (r.get("primary"), r.get("secondary")) if w and (w.get("used_percent") or 0) >= 100]
        reset = max((x for x in full if x), default=None)
    return {"kind": "codex", "id": meta.get("id"), "err": p.get("turn_id"), "at": iso(last_turn.get("timestamp")),
            "reset": reset, "cwd": meta.get("cwd") or HOME, "headless": meta.get("originator") == "codex_exec",
            "text": (err.get("message") or "")[:120]}


def act_codex(s, dry):
    cwd = s["cwd"] if os.path.isdir(s["cwd"]) else HOME
    if s["headless"]:  # `codex exec resume` reuses the run's saved cwd and sandbox
        if dry:
            return f"would run headless: codex exec resume {s['id']} {NUDGE}"
        spawn(["codex", "exec", "resume", s["id"], NUDGE], cwd, dict(os.environ), s["id"])
        return f"resumed headless: codex exec resume {s['id']} (output: {DIR}/run-{s['id'][:8]}.log)"
    # A Codex TUI's thread id isn't visible from outside (the app-server daemon writes the rollout; no pid in its
    # DB). A pane is taken to be this thread only if it runs in the thread's cwd, its last lines show this error,
    # and no other stuck Codex thread has the same cwd. A codex window in that cwd that doesn't match: ask.
    needle = s["text"][:40]
    panes = [a for a in (ap.herdr("agent", "list") or {}).get("agents", [])
             if a.get("agent") == "codex" and os.path.realpath(a.get("foreground_cwd") or "") == os.path.realpath(cwd)]
    hit = [a for a in panes if needle and needle in ap.sh("herdr", "pane", "read", a["pane_id"], "--source", "visible", "--lines", "15").stdout]
    if len(hit) == 1 and s.get("cwd_unique"):
        a = hit[0]
        if a.get("agent_status") == "working" or a.get("focused"):
            return "wait: codex pane busy / you're in it"
        if not dry:
            ap.sh("herdr", "pane", "run", a["pane_id"], NUDGE)
        return f"continued in codex pane {a['pane_id']}"
    if hit or panes or codex_tui_in(cwd):
        return f"NEEDS ATTENTION: codex session {s['id'][:8]} ({cwd}) stopped at a limit; can't tell which codex window it is. Type '{NUDGE}' there, or run: codex resume {s['id']}"
    if not herdr_up():
        return f"NEEDS ATTENTION: codex session {s['id'][:8]} stopped at a limit and herdr isn't running. Run: cd {shlex.quote(cwd)} && codex resume {s['id']}"
    cmd = f"cd {shlex.quote(cwd)} && codex resume {s['id']}"
    if dry:
        return f"would open a herdr tab: {cmd}"
    return revive_in_tab(cmd, cwd, codex_ready)


def codex_tui_in(cwd):
    """a codex TUI running in this cwd anywhere (also outside herdr): don't open a second one on the thread."""
    for l in ap.sh("ps", "-axo", "pid=,command=").stdout.splitlines():
        pid, _, cmd = l.strip().partition(" ")
        if re.search(r"(^|/)codex(\s|$)", cmd) and not re.search(r"(^|/)codex\s+(exec|app-server)\b", cmd):
            r = ap.sh("lsof", "-a", "-p", pid, "-d", "cwd", "-Fn", timeout=5).stdout
            if any(x[1:] and os.path.realpath(x[1:]) == os.path.realpath(cwd) for x in r.splitlines() if x.startswith("n")):
                return True
    return False


def codex_ready(p):
    for _ in range(60):
        time.sleep(1)
        screen = ap.sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "15").stdout
        if "›" in screen or "context left" in screen:
            time.sleep(2)
            return True
    return False


# ---------- shared ----------

def herdr_up():
    return ap.sh("herdr", "status", "server").stdout.find("running") >= 0


def revive_in_tab(cmd, cwd, ready):
    t = ap.herdr("tab", "create", "--cwd", cwd, "--label", "rl-resume", "--no-focus")
    if not t:
        return "FAILED: herdr tab create"
    p = t["root_pane"]["pane_id"]
    ap.sh("herdr", "pane", "run", p, cmd)
    r = ready(p)
    if r is not True and not str(r).startswith("moved"):
        # never leave a half-started copy behind: the next try would open a second one on the same session
        ap.sh("herdr", "pane", "send-keys", p, "C-c")
        time.sleep(1)
        ap.sh("herdr", "pane", "send-keys", p, "C-c")
        time.sleep(2)
        ap.sh("herdr", "pane", "close", p)
        return f"FAILED: resume didn't reach a prompt ({r}); closed that tab, will retry with backoff"
    if AUTO_ARMED.search(ap.sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "15").stdout):
        return f"resumed in new herdr tab, pane {p}; still limited, so its own auto-continue is armed"
    ap.sh("herdr", "pane", "run", p, NUDGE)
    return f"resumed in new herdr tab, pane {p}"


def spawn(argv, cwd, env, sid):
    out = open(f"{DIR}/run-{sid[:8]}.log", "a")
    subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def scan(now):
    """stuck sessions; a file is only re-read when its mtime changed (cache in SCAN_CACHE)."""
    old, new, found, superseded = jload(SCAN_CACHE, {}), {}, [], set()
    for pattern, fn in ((f"{HOME}/.claude/projects/*/*.jsonl", claude_stuck),
                        (f"{HOME}/.codex/sessions/*/*/*/*.jsonl", codex_stuck)):
        for f in glob.glob(pattern):
            try:
                m = os.path.getmtime(f)
            except OSError:
                continue
            if now - m >= HORIZON:
                continue
            if f in old and old[f][0] == m and len(old[f]) == 3:
                s, forks = old[f][1], old[f][2]
            else:
                try:
                    s, forks = fn(f), forked_from(f)
                except Exception:  # one odd transcript must not stop the scan
                    s, forks = None, []
            new[f] = [m, s, forks]
            superseded.update(forks)
            if s:
                found.append(s)
    jsave(SCAN_CACHE, new)
    # a fork / "Copy to … and continue" copy carries on the conversation under a new id: never revive the original
    return [s for s in found if s["id"] and now - s["at"] < HORIZON and s["id"] not in superseded]


def forked_from(path):
    with open(path, "rb") as f:
        head = f.read(256 * 1024).decode("utf-8", "replace")
    return sorted(set(re.findall(r'"forkedFrom":\{"sessionId":"([0-9a-f-]{36})"', head)))


def due(s, st, now):
    """when to act: after the reset (+grace) and after the backoff since our last try."""
    if s["kind"] == "claude" and not s["headless"]:
        # Claude's own timer fires at the reset, or right after a wake if the Mac slept through it: let it go first
        t = max(s["reset"] or s["at"] + 900, WAKE) + GRACE_LIVE
    else:
        t = (s["reset"] + GRACE) if s["reset"] else s["at"] + 900
    n = st.get("tries", 0)
    if n:
        t = max(t, st["last"] + min(900 * 2 ** (n - 1), 4 * 3600))
    return t


def last_wake():
    m = re.search(r"sec = (\d+)", ap.sh("sysctl", "-n", "kern.waketime").stdout)
    return int(m.group(1)) if m else 0


WAKE = last_wake()
BOOT = int((re.search(r"sec = (\d+)", ap.sh("sysctl", "-n", "kern.boottime").stdout) or [0, 0])[1])


def under(path, top):
    path, top = os.path.realpath(path), os.path.realpath(top)
    return path == top or path.startswith(top.rstrip("/") + "/")


def tick(dry):
    os.makedirs(DIR, exist_ok=True)
    lock = open(f"{DIR}/lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # previous tick still running
    now = float(os.environ.get("RL_NOW") or time.time())  # RL_NOW: test override
    state, skip = jload(STATE, {}), set(open(SKIP_FILE).read().split()) if os.path.exists(SKIP_FILE) else set()
    stuck = {s["id"]: s for s in scan(now)}
    from collections import Counter
    real = lambda s: os.path.realpath(s["cwd"])
    codex_cwds = Counter(real(s) for s in stuck.values() if s["kind"] == "codex" and s["id"] not in skip)
    for s in stuck.values():
        s["cwd_unique"] = codex_cwds[real(s)] == 1
    for sid in list(state):  # a successful turn since (or gone past the horizon): forget it
        if sid not in stuck:
            if not dry:
                log(f"{sid[:8]} cleared (ran again or out of horizon) after {state[sid].get('tries', 0)} tries")
            del state[sid]
    acted = 0
    for s in sorted(stuck.values(), key=lambda s: s["at"]):
        if s["id"] in skip or any(under(s["cwd"], c[4:]) for c in skip if c.startswith("cwd:")):
            continue
        st = state.setdefault(s["id"], {})
        if st.get("tries", 0) >= MAX_TRIES:
            if not st.get("gave_up"):
                st["gave_up"] = True
                log(f"{s['id'][:8]} GAVE UP after {MAX_TRIES} tries: {s['text']}")
                notify(f"gave up resuming {s['kind']} {s['id'][:8]} ({s['cwd']})")
            continue
        s["due"], s["now"] = due(s, st, now), now
        if now < s["due"] or acted >= PER_TICK:
            continue
        try:
            res = (act_claude if s["kind"] == "claude" else act_codex)(s, dry)
        except Exception as e:  # one bad session must not stop the others
            res = f"FAILED: {type(e).__name__}: {e}"
        if res.startswith("wait"):
            if dry:
                log(f"[dry] {s['kind']} {s['id'][:8]}: {res}")
            elif now - st.setdefault("waiting_since", now) > 1800 and not st.get("told_wait"):
                st["told_wait"] = True  # e.g. a dialog left open in that pane: say so once
                log(f"{s['kind']} {s['id'][:8]}: still waiting after 30 min: {res}")
                notify(f"{s['id'][:8]} can't be continued yet: {res}")
                jsave(STATE, state)
            continue
        log(f"{'[dry] ' if dry else ''}{s['kind']} {s['id'][:8]} ({s['cwd']}): {res}")
        if dry:
            continue
        acted += 1
        st.update(tries=st.get("tries", 0) + 1, last=now, err=s["err"])
        st.pop("waiting_since", None)
        if res.startswith("NOTICE"):  # nothing more will be done for this one
            st["tries"] = MAX_TRIES
            st["gave_up"] = True
        jsave(STATE, state)  # right away: whatever fails below must not make the next tick repeat this action
        if res.startswith(("NEEDS ATTENTION", "NOTICE")) and not st.get("told"):
            st["told"] = True
            jsave(STATE, state)
            notify(res[:200])
    if not dry:
        jsave(STATE, state)


def hook():
    """StopFailure: record what the transcript doesn't say: the account, and whether a headless caller opted in
    (RL_RESUME=0 = opt out of headless reruns; extra flags for a rerun in RL_RESUME_ARGS). One file per session: hooks fire all at once."""
    try:
        sid = json.load(sys.stdin)["session_id"]
        if not re.fullmatch(r"[0-9a-f-]{36}", sid):
            return
        os.makedirs(ACCTS, exist_ok=True)
        jsave(f"{ACCTS}/{sid}.json", {
            "acct": "claude-c" if os.environ.get("CLAUDE_CONFIG_DIR", "").rstrip("/").endswith("/.claude-c") else "claude",
            "optout": os.environ.get("RL_RESUME") == "0", "args": os.environ.get("RL_RESUME_ARGS", "")})
    except Exception:
        pass  # a hook must never get in the way


def hook_rec(sid):
    return jload(f"{ACCTS}/{sid}.json", {})


def status():
    os.makedirs(DIR, exist_ok=True)
    now = float(os.environ.get("RL_NOW") or time.time())  # RL_NOW: test override
    state = jload(STATE, {})
    for s in scan(now):
        st = state.get(s["id"], {})
        when = time.strftime("%m-%d %H:%M", time.localtime(due(s, st, now)))
        print(f"{s['kind']:6} {s['id'][:8]} tries={st.get('tries', 0)} next={when} {'headless' if s['headless'] else 'interactive'} {s['cwd']}  {s['text'][:60]}")
    sys.stdout.flush()
    os.system(f"tail -15 {shlex.quote(LOG)} 2>/dev/null")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    hook() if cmd == "hook" else tick("--dry" in sys.argv) if cmd == "tick" else status()
