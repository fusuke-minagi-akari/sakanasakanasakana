#!/usr/bin/env python3
"""Spread Claude work over the claude (a) and claude-c (c) accounts by weekly headroom; Codex (x) optional.

usage: acct_pick.py                    table + recommendation
       acct_pick.py --best             print only the letter (a|c[|x])
       acct_pick.py --record ACCT      statusline: merge stdin's rate_limits into ACCT's cache, print "→swap-c" hint
       acct_pick.py --codex ...        also consider Codex (table/--best/--swap/--run)
       acct_pick.py --swap ...         exec swap.py <best> (extra args passed through)
       acct_pick.py --run ...          exec claude / claude-c on the best account (extra args passed through)
       acct_pick.py --move PANE claude|claude-c     move one herdr pane's Claude (same safety checks)
       acct_pick.py --balance [--apply] [--max N] [--wait HOURS] [--detach] [--only PANE,PANE]
                    plan (dry run) or move other Claude windows (herdr panes) between accounts. --wait: keep going,
                    moving windows as they free up (end of turn etc.); --detach: in the background (log: balance.log);
                    --only: consider just these panes (staged rollout / tests)

Data: every statusline render passes its session's rate_limits to --record. Sessions report the numbers from
their own last API call, so stale windows report stale numbers: the cache keeps the highest used% per reset
window (usage only grows inside a window). An account's numbers are only as fresh as its last active session here.
Codex: rate_limits from the newest ~/.codex/sessions transcript.

Score = weekly % left / days until the weekly reset ("% per day you may still burn"): budget that resets soon is
spent first, since leftover is lost at reset. An account whose 5h window is >= 90% used scores 0.

--balance: target share of windows per account = its score share. Only windows that are certainly safe to
restart are moved (see movable()); each is /exit-ed in its pane, then resumed there under the other account.
"""
import concurrent.futures, datetime, fcntl, glob, json, os, re, shlex, subprocess, sys, time

HOME = os.path.expanduser("~")
CACHE = f"{HOME}/.claude/cache/acct-usage"
WEEK, FIVE_H = 7 * 86400, 5 * 3600
LETTER = {"claude": "a", "claude-c": "c", "codex": "x"}
MARGIN = 1.3  # hint only when best scores 30% above current, so the hint doesn't flap
# a window must have finished its turn this long ago (lets the user read/answer first; env override for tests)
IDLE_S = int(os.environ.get("ACCT_PICK_IDLE_S", 90))
# each move makes the new account re-read the window's whole context once (no prompt cache there): spread them out
PER_PASS = 3
# reasons that won't clear while the process lives: --wait doesn't wait for these windows
PERMANENT = ("this window", "not in a herdr pane", "open in more than one", "not started from", "launch args",
             "transcript not found", "used ", "published/watches")


def window(used, resets_at, length, now):
    """(used%, seconds to reset); a window whose reset already passed is empty."""
    if used is None or not resets_at or resets_at <= now:
        return 0.0, length
    return float(used), resets_at - now


def merge(old, new):
    """Per window: newer reset wins; same reset -> max used (a stale session can't lower it)."""
    out = dict(old)
    for k, w in (new or {}).items():
        if not isinstance(w, dict) or w.get("resets_at") is None:
            continue
        o = out.get(k) or {}
        if o.get("resets_at") is None or w["resets_at"] > o["resets_at"] + 600:
            out[k] = w
        elif abs(w["resets_at"] - o["resets_at"]) <= 600 and (w.get("used_percentage") or 0) > (o.get("used_percentage") or 0):
            out[k] = w
    return out


def load(acct):
    try:
        return json.load(open(f"{CACHE}/{acct}.json"))
    except (OSError, ValueError):
        return None


def record(acct, payload):
    rl = (payload or {}).get("rate_limits")
    if not isinstance(rl, dict):
        return
    now = time.time()
    span = {"five_hour": FIVE_H, "seven_day": WEEK}
    # a reset further away than the window is long can't be real; caching it would pin the window until then
    rl = {k: w for k, w in rl.items() if isinstance(w, dict) and k in span
          and isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] <= now + span[k] + 3600}
    if not rl:
        return
    old = load(acct) or {}
    d = {"rate_limits": merge(old.get("rate_limits") or {}, rl), "seen": int(time.time())}
    if d["rate_limits"] == old.get("rate_limits"):
        return  # idle sessions re-send old numbers every render: "seen" = when the numbers last changed
    os.makedirs(CACHE, exist_ok=True)
    tmp = f"{CACHE}/{acct}.json.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, f"{CACHE}/{acct}.json")


def claude(acct, now):
    d = load(acct)
    if d is None:
        return None  # never seen on this machine
    rl = d.get("rate_limits") or {}
    w, f = rl.get("seven_day") or {}, rl.get("five_hour") or {}
    return (*window(w.get("used_percentage"), w.get("resets_at"), WEEK, now),
            window(f.get("used_percentage"), f.get("resets_at"), FIVE_H, now)[0], now - d.get("seen", 0))


def codex(now):
    files = sorted(glob.glob(f"{HOME}/.codex/sessions/*/*/*/*.jsonl"), key=os.path.getmtime, reverse=True)[:5]
    for p in files:
        last = None
        for line in open(p, errors="replace"):
            if '"rate_limits"' in line:
                last = line
        if last:
            try:
                ev = json.loads(last)
            except ValueError:
                continue
            rl = (ev.get("payload") or {}).get("rate_limits") or {}
            prim, sec = rl.get("primary") or {}, rl.get("secondary") or {}
            # the 7-day window is whichever has window_minutes 10080; the other (if any) is the short one
            wk, sh = (prim, sec) if prim.get("window_minutes", 0) >= 10080 else (sec, prim)
            return (*window(wk.get("used_percent"), wk.get("resets_at"), WEEK, now),
                    window(sh.get("used_percent"), sh.get("resets_at"), FIVE_H, now)[0], now - os.path.getmtime(p))
    return None


def score(r):
    if r is None:
        return 50.0  # unknown: assume usable but rank below any known account with real headroom
    wk_used, to_reset, h5, _ = r
    return (100 - wk_used) / max(to_reset / 86400, 0.25) if h5 < 90 and wk_used < 98 else 0.0


def rank(with_codex, now=None):
    now = now or time.time()
    rows = {"claude": claude("claude", now), "claude-c": claude("claude-c", now)}
    if with_codex:
        rows["codex"] = codex(now)
    return sorted(((n, r, score(r)) for n, r in rows.items()), key=lambda s: -s[2])


def table(scored):
    print(f"{'account':<10} {'7d used':>7} {'resets in':>9} {'5h used':>7} {'%/day left':>10} {'data age':>9}")
    for name, r, sc in scored:
        if r is None:
            print(f"{name:<10} {'?':>7} {'?':>9} {'?':>7} {'?':>10} {'no data':>9}")
            continue
        wk, to_reset, h5, age = r
        print(f"{name:<10} {wk:>6.0f}% {to_reset / 86400:>8.1f}d {h5:>6.0f}% {sc:>10.1f} {age / 3600:>8.1f}h")
    print(f"\nbest: {scored[0][0]}  (swap-auto / claude-auto use this)")


# ---------- --balance: move other windows ----------

KEEP_FLAGS = {"--dangerously-skip-permissions": 0, "--allow-dangerously-skip-permissions": 0, "--permission-mode": 1,
              "--model": 1, "--add-dir": 1, "--settings": 1, "--mcp-config": 1, "--effort": 1, "--chrome": 0, "--ide": 0}
DROP_FLAGS = {"--resume": 1, "-r": 1, "--continue": 0, "-c": 0}
# "N background tasks" / "/tasks" also count monitors and crons, which are re-created after a move; running shells,
# subagents and workflows are checked directly instead
FOOTER_BUSY = re.compile(r"\bshells?\b|esc to interrupt")
# artifact comment watches belong to the account that published, and resume with the session: moving it to the
# other account silently drops automatic comment replies (seen 12/11 on a moved window), so never move these
ARTIFACT_TOOLS = re.compile(rb'"name":"(Artifact|ArtifactComments)"')
# in-memory state of the running process that a restart silently drops (running background shells and subagents
# are checked directly: child processes / subagents/*.meta.json)
BLOCK_TOOLS = re.compile(rb'"name":"(TeamCreate)"')  # loops/crons/monitors are re-created after the move (rearm)


def sh(*cmd, timeout=20):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def herdr(*args):
    r = sh("herdr", *args)
    return json.loads(r.stdout)["result"] if r.returncode == 0 and r.stdout.startswith("{") else None


def env_acct(pid):
    env = sh("ps", "eww", "-o", "command=", "-p", str(pid)).stdout
    return "claude-c" if re.search(rf"(^|\s)CLAUDE_CONFIG_DIR={re.escape(HOME)}/\.claude-c/?(\s|$)", env) else "claude"


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def live_sessions():
    """sessionId -> session file dict (+acct) for every live local interactive Claude."""
    out = {}
    for f in glob.glob(f"{HOME}/.claude/sessions/*.json"):
        try:
            d = json.load(open(f))
        except (OSError, ValueError):
            continue
        if d.get("kind") == "interactive" and d.get("sessionId") and isinstance(d.get("pid"), int) and d["pid"] > 0 and alive(d["pid"]):
            d["acct"] = env_acct(d["pid"])
            out[d["sessionId"]] = d
    return out


def pane_sessions(sessions):
    """sessionId -> herdr pane, matched by the pane's foreground claude pid (herdr's own agent_session id can lag
    behind: after a "Copy to" resume the pane runs a new session id)."""
    by_pid = {s["pid"]: sid for sid, s in sessions.items()}
    out = {}
    for a in (herdr("agent", "list") or {}).get("agents", []):
        if a.get("agent") != "claude":
            continue
        info = (herdr("pane", "process-info", "--pane", a["pane_id"]) or {}).get("process_info", {})
        for q in info.get("foreground_processes", []):
            if q.get("pid") in by_pid:
                out[by_pid[q["pid"]]] = a
    return out


def fresh(sid):
    """Current (session, pane) for a session id, or (None, None)."""
    ss = live_sessions()
    return ss.get(sid), pane_sessions(ss).get(sid)


def kept_args(pid):
    """Launch flags to carry over, or None if argv has anything we don't understand (prompt text, unknown flag)."""
    try:
        argv = shlex.split(sh("ps", "-o", "command=", "-p", str(pid)).stdout.strip())[1:]
    except ValueError:
        return None
    keep, i = [], 0
    while i < len(argv):
        a = argv[i]
        name = a.split("=", 1)[0]
        if name in DROP_FLAGS:
            i += 1 + (DROP_FLAGS[name] if "=" not in a else 0)
        elif name in KEEP_FLAGS:
            n = KEEP_FLAGS[name] if "=" not in a else 0
            if any(set(x) & set("'\"{}") for x in argv[i:i + 1 + n]):
                return None  # ps drops the original quoting: don't relaunch a mangled value
            keep += argv[i:i + 1 + n]
            i += 1 + n
        else:
            return None
    return keep


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def prompt_text(pane):
    """What is typed in Claude's prompt box. Claude Code draws its suggested next prompt (and the empty-box hint)
    dim (ESC[2m); in plain text that looks exactly like an unsent draft, so dim text is dropped. None: no prompt."""
    lines = sh("herdr", "pane", "read", pane, "--source", "visible", "--lines", "30", "--format", "ansi").stdout.splitlines()
    plain = [ANSI.sub("", l) for l in lines]
    # the input box's edges; herdr writes a pane label into the rule (at its end, or its start in narrow panes)
    # (in a narrow pane the label can leave just one ─ at the end)
    rule = lambda l: l.strip().startswith("───") or l.strip().endswith("─")
    # the input row sits right under the box's top edge; a ❯ elsewhere is old conversation or a menu
    at = [i for i, l in enumerate(plain) if l.lstrip().startswith("❯") and i and rule(plain[i - 1])]
    if not at:
        return None
    box = []
    for raw, l in zip(lines[at[-1]:], plain[at[-1]:]):
        if box and rule(l):
            break  # bottom edge of the prompt box
        box.append(ANSI.sub("", re.sub(r"\x1b\[2m.*?(\x1b\[0m|\x1b\[22m|$)", "", raw)))
    return " ".join(x.replace("\xa0", " ").strip() for x in box).strip().lstrip("❯").strip()


def screen_ok(pane):
    """Prompt box empty and footer shows no background work / dialog."""
    text = sh("herdr", "pane", "read", pane, "--source", "visible", "--lines", "12").stdout
    rows = [l.rstrip() for l in text.splitlines() if l.strip() and not set(l.strip()) <= set("─")]
    prompt = [i for i, l in enumerate(rows) if l.lstrip().startswith("❯")]
    if not prompt:
        return "no empty prompt on screen (dialog/menu open?)"
    i = prompt[-1]
    if prompt_text(pane):
        return "unsent text in the prompt"
    footer = "\n".join(rows[i + 1:])
    if re.search(r"plan mode on|accept edits on", footer):
        return "permission mode changed in the window (plan/accept-edits): a restart would reset it"
    if "⧉" in footer:  # Claude Code's marker for artifacts this session watches (tied to the account)
        return "published/watches an artifact (⧉ in footer)"
    m = FOOTER_BUSY.search(footer)
    return f"footer shows '{m.group()}'" if m else None


def transcript(sid):
    hits = glob.glob(f"{HOME}/.claude/projects/*/{sid}.jsonl")
    return max(hits, key=os.path.getmtime) if hits else None


def session_state(path, started_ms, now=None):
    """What this process holds only in memory and loses on restart, from its transcript (records since it started):
    {"crons": [CronCreate input], "monitors": [Monitor input], "wakeup": ScheduleWakeup input + "at" (epoch s) or None,
     "workflows": int still running, "monitor_cmds": [command]}"""
    now = now or time.time()
    since = datetime.datetime.fromtimestamp(started_ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    uses, crons, monitors, workflows, wakeup, ended, deleted = {}, {}, {}, {}, None, set(), set()
    cwd = None  # Bash's last working dir
    with open(path, "rb") as f:
        for line in f:
            if not (b'"tool_use"' in line or b'"tool_result"' in line or b"task-notification" in line):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if (d.get("timestamp") or "")[:19] < since:
                continue
            content = (d.get("message") or {}).get("content")
            att = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
            if isinstance(att.get("prompt"), str):  # notices that arrived mid-turn are queued as attachments
                content = att["prompt"]
            if isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
                content = "".join(b.get("text", "") for b in content)  # some notices come as text blocks
            if isinstance(content, str):
                if "<task-notification>" in content and ("<status>" in content or "Monitor expired" in content):
                    ended.update(re.findall(r"<(?:task-id|tool-use-id)>([^<]+)<", content))
                continue
            res = d.get("toolUseResult") if isinstance(d.get("toolUseResult"), dict) else {}
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    uses[b["id"]] = (b["name"], b.get("input") or {})
                    if b["name"] == "CronDelete":
                        deleted.add(str((b.get("input") or {}).get("id")))
                    if b["name"] == "TaskStop":
                        ended.add(str((b.get("input") or {}).get("task_id")))
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in uses and not b.get("is_error"):
                    name, inp = uses[b["tool_use_id"]]
                    if name == "CronCreate" and res.get("id"):
                        crons[res["id"]] = (inp, res)
                    elif name == "Monitor" and res.get("taskId"):
                        started = datetime.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
                        # a monitor never outlives its timeout (<= 30 min), whatever the notices say
                        if res.get("persistent") or inp.get("persistent") or \
                                started + (res.get("timeoutMs") or inp.get("timeout_ms") or 300000) / 1000 > now:
                            monitors[res["taskId"]] = (inp, b["tool_use_id"])
                    elif name == "Workflow":
                        workflows[b["tool_use_id"]] = res.get("taskId") or res.get("runId")
                    elif name == "ScheduleWakeup":
                        wakeup = None if inp.get("stop") else {**inp, "at": (res.get("scheduledFor") or 0) / 1000}
                    if d.get("cwd"):
                        cwd = d["cwd"]
    live_crons = [inp for cid, (inp, res) in crons.items() if cid not in deleted
                  and not (not res.get("recurring", True) and (res.get("nextFireAt") or 0) / 1000 < now)]
    live_mon = [inp for tid, (inp, use) in monitors.items() if tid not in ended and use not in ended]
    running_wf = sum(1 for use, tid in workflows.items() if use not in ended and tid not in ended)
    if wakeup and wakeup["at"] < now - 120:  # fired and not rescheduled: ended
        wakeup = None
    return {"crons": live_crons, "monitors": live_mon, "wakeup": wakeup, "workflows": running_wf,
            "monitor_cmds": [m.get("command") for m in live_mon if m.get("command")], "cwd": cwd}


def exit_dialog_filter(rows, st):
    """The /exit "Background work is running" dialog lists exactly what is still running. Returns (state limited
    to those items, None) or (None, item) for a listed item this script can't re-create (shell, agent, ...).
    Tasks stopped from the "↓ to manage" menu leave no trace in the transcript, so this is the only way to tell."""
    try:
        i = next(k for k, r in enumerate(rows) if r.startswith("The following will stop"))
    except StopIteration:
        return st, None
    items = []
    for r in rows[i + 1:]:
        if re.match(r"(❯\s*)?\d+\.", r):
            break
        items.append(r)
    norm = lambda x: re.sub(r"\s+", " ", x or "").strip().rstrip("…").strip()
    same = lambda a, b: bool(a) and bool(b) and (norm(a).startswith(norm(b)) or norm(b).startswith(norm(a)))
    crons, mons, wake = [], [], None
    for it in items:
        parts = [x.strip() for x in it.split("·")]
        kind, text = parts[0], parts[-1]
        if kind == "monitor":
            m = next((m for m in st["monitors"] if m not in mons and same(m.get("description"), text)), None)
        elif kind == "scheduled task" and "wakes in" in it:
            m = st["wakeup"] if st["wakeup"] and same(st["wakeup"].get("prompt"), text) else None
        elif kind == "scheduled task":
            m = next((c for c in st["crons"] if c not in crons and same(c.get("prompt"), text)), None)
        else:
            m = None
        if m is None:
            return None, it
        if kind == "monitor":
            mons.append(m)
        elif "wakes in" in it:
            wake = m
        else:
            crons.append(m)
    return {**st, "crons": crons, "monitors": mons, "wakeup": wake}, None


def rearm_prompt(st, to, launch_cwd=None):
    """One line (Enter submits) telling the moved session what the restart reset: its Bash working directory, and
    the session-only tasks to re-create. None: nothing to say."""
    items = [f"CronCreate({json.dumps({k: c[k] for k in ('cron', 'prompt', 'recurring') if k in c}, ensure_ascii=False)})"
             for c in st["crons"]]
    items += [f"Monitor({json.dumps({k: m[k] for k in ('command', 'ws', 'description', 'timeout_ms') if k in m}, ensure_ascii=False)})"
              for m in st["monitors"]]
    w = st["wakeup"]
    if w:  # (monitors re-created with their full timeout: the session re-arms them on expiry as usual)
        items.append("ScheduleWakeup(" + json.dumps({"delaySeconds": int(max(60, w["at"] - time.time())), "prompt": w.get("prompt", ""),
                                                      "reason": w.get("reason", "")}, ensure_ascii=False) + ")")
    cd = st.get("cwd") if st.get("cwd") and st.get("cwd") != launch_cwd else None
    if not items and not cd:
        return None
    msg = "[balance] This window was just restarted to move it to the " + to + " account. "
    if cd:
        msg += f"The restart put your Bash shell back in {json.dumps(launch_cwd)}; first run Bash: cd {shlex.quote(cd)} . "
    if items:
        msg += ("Session-only tasks ended with the old process. Re-create exactly these, with exactly these arguments: "
                + " ; ".join(items) + " . ")
    return msg + "Then reply with one line saying what you did, and do nothing else."  # json.dumps: no raw newline


def stateful_since(path, started_ms):
    """A loop/cron/monitor/workflow/background task started by this process (in-memory; lost on restart)."""
    since = datetime.datetime.fromtimestamp(started_ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    with open(path, "rb") as f:
        for line in f:
            if BLOCK_TOOLS.search(line) and b'"tool_use"' in line:
                m = re.search(rb'"timestamp":"([^"]+)"', line)
                if m and m.group(1).decode()[:19] >= since:
                    return BLOCK_TOOLS.search(line).group().decode()
    return None


def subagent_running(path, started_ms):
    for m in glob.glob(path[:-6] + "/subagents/*.meta.json"):
        try:
            if json.load(open(m)).get("finished") is True:
                continue
            if os.path.getmtime(m[:-10] + ".jsonl") * 1000 >= started_ms:  # unfinished (or old format) and from this run
                return True
        except (OSError, ValueError):
            return True
    return False


def fuq_jobs(sid):
    """Offload jobs this session still waits on (the waiter process gives up after ~4h, the jobs don't)."""
    import sqlite3
    dbp = os.path.join(os.environ.get("OFFLOAD_CACHE", f"{HOME}/.cache/offload"), "fuq.db")
    if not os.path.exists(dbp):
        return False
    try:
        with sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=5) as c:
            return c.execute("select 1 from jobs where session=? and status in ('queued','staging','running') union all "
                             "select 1 from launches where session=? and detached=1 and status='started' and t>? limit 1",
                             (sid, sid, time.time() - 7 * 86400)).fetchone() is not None
    except sqlite3.Error:
        return True  # can't tell -> don't move
    

def focused(pane_id):
    return any(a.get("pane_id") == pane_id and a.get("focused") for a in (herdr("agent", "list") or {}).get("agents", []))


def bg_shells(kids, monitor_cmds):
    """Child commands that are tool shells and not one of the live monitors (which are re-created after a move).
    Each tool shell runs `... eval '<command>' < /dev/null && pwd -P >| <file>`; ps prints newlines as \\012 and the
    shell escapes ' as '\\'' or '"'"'. A child is a monitor only if its command equals a live monitor's, once each."""
    unq = lambda x: re.sub(r"\s", "", x.replace("\\012", "\n").replace("'\\''", "'").replace("'\"'\"'", "'"))
    mons = [unq(c) for c in monitor_cmds]
    shells = []
    for k in kids:
        if "shell-snapshots" not in k:
            continue
        m = re.search(r"eval '(.*)' < /dev/null && pwd -P >\| \S+$", k.strip(), re.S)
        cmd = unq(m.group(1)) if m else None
        mons.remove(cmd) if cmd in mons else shells.append(k)
    return shells


def movable(s, pane, me):
    """None if this window can be restarted without losing anything, else the reason."""
    pid = s["pid"]
    if s["sessionId"] == me or pane["pane_id"] == os.environ.get("HERDR_PANE_ID"):
        return "this window"
    # "shell" = between turns with a background task (monitor or shell); which one is checked below
    if s.get("status") not in ("idle", "shell") or pane.get("agent_status") not in ("idle", "done"):
        return f"turn in progress ({s.get('status')}/{pane.get('agent_status')})"
    if time.time() - s.get("statusUpdatedAt", 0) / 1000 < IDLE_S:
        return f"turn ended < {IDLE_S}s ago"
    if focused(pane["pane_id"]):
        return "you're in this window (focused)"  # keystrokes during the restart would land in the shell
    t = transcript(s["sessionId"])
    if not t:
        return "transcript not found"
    st = session_state(t, s.get("startedAt", 0))
    if st["workflows"]:
        return "workflow running"
    if st["wakeup"] and st["wakeup"]["at"] - time.time() < 150:
        return "its loop wakes within 2.5 min"
    kids = [sh("ps", "-ww", "-o", "command=", "-p", c).stdout for c in sh("pgrep", "-P", str(pid)).stdout.split()]
    shells = bg_shells(kids, st["monitor_cmds"])
    if shells:
        return "background shell running"
    # an idle fuq waiter alone is harmless (it times out); real queued/running jobs or an unread notice are not
    if fuq_jobs(s["sessionId"]) or os.path.exists(f"{os.environ.get('OFFLOAD_CACHE', HOME + '/.cache/offload')}/inbox/{s['sessionId']}.jsonl"):
        return "offload job pending / unread job notice"
    info = herdr("pane", "process-info", "--pane", pane["pane_id"])
    shell = (info or {}).get("process_info", {}).get("shell_pid")
    if not shell or sh("ps", "-o", "ppid=", "-p", str(pid)).stdout.strip() != str(shell):
        return "not started from the pane's shell"
    if kept_args(pid) is None:
        return "launch args not understood"
    if subagent_running(t, s.get("startedAt", 0)):
        return "a subagent is still running"
    with open(t, "rb") as f:
        if any(ARTIFACT_TOOLS.search(line) and b'"tool_use"' in line for line in f):
            return "published/watches an artifact (watch is tied to the account)"
    tool = stateful_since(t, s.get("startedAt", 0))
    if tool:
        return f"used {tool} (in-memory state)"
    return screen_ok(pane["pane_id"])


def move(s, pane, to):
    try:
        return _move(s, pane, to)
    except Exception as e:  # report instead of dying: a pane may already be at its shell
        return (f"FAILED ({type(e).__name__}: {e}); if pane {pane['pane_id']} is at a shell, resume by hand: "
                f"cd {shlex.quote(s['cwd'])} && {'claude-c' if to == 'claude-c' else 'claude'} --resume {s['sessionId']}")


def _move(s, pane, to):
    """/exit the window's Claude, wait for it to die, resume the same session there under `to`."""
    s, pane = fresh(s["sessionId"])
    if not (s and pane):
        return "skipped: session no longer in its pane"
    pid, sid, p = s["pid"], s["sessionId"], pane["pane_id"]
    why = movable(s, pane, None)  # re-check right before acting
    if why:
        return f"skipped: {why}"
    args = kept_args(pid)
    state = session_state(transcript(sid), s.get("startedAt", 0))  # what the old process holds in memory
    shell = herdr("pane", "process-info", "--pane", p)["process_info"]["shell_pid"]
    now_s = live_sessions().get(sid, {})
    why = (screen_ok(p) or ("you're in this window (focused)" if focused(p) else None)  # last look before typing
           or (None if now_s.get("status") in ("idle", "shell") else "a turn just started (cron/loop/monitor event)"))
    if why:
        return f"skipped: {why}"
    note = rearm_prompt(state, to, s["cwd"])
    if note:  # on record before anything happens, in case this move is cut short
        print(f"  {p} {sid[:8]}: after the move it needs: {note}", flush=True)
    sh("herdr", "pane", "run", p, "/exit")
    deadline = time.time() + 30
    while time.time() < deadline:
        if not alive(pid):
            break
        if live_sessions().get(sid, {}).get("status") == "busy":
            deadline = max(deadline, time.time() + 30)  # a turn started at the same moment: /exit runs after it
        # with monitors/crons/loops running, /exit asks first. "Exit and stop tasks": they are re-created below.
        # Never "Move to background": the old process would keep the session open while the new one resumes it.
        rows = [l.strip() for l in sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "20").stdout.splitlines() if l.strip()]
        if any("Background work is running" in r for r in rows) and any("enter to confirm" in r for r in rows):
            cur = next((r[1:].strip() for r in reversed(rows) if r.startswith("❯")), "")
            limited, unknown = exit_dialog_filter(rows, state)
            if unknown:  # something only the old process can keep running: stay, leave the window as it was
                for _ in range(8):
                    cur = next((r[1:].strip() for r in reversed(rows) if r.startswith("❯")), "")
                    if re.match(r"(\d+\.\s*)?Stay\b", cur):
                        sh("herdr", "pane", "send-keys", p, "Enter")
                        return f"skipped: exiting would stop '{unknown}' (chose Stay)"
                    sh("herdr", "pane", "send-keys", p, "Down")
                    time.sleep(0.5)
                    rows = [l.strip() for l in sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "20").stdout.splitlines() if l.strip()]
                return f"NEEDS ATTENTION: exit dialog in pane {p} lists '{unknown}'; choose 'Stay' there"
            if limited != state:
                state, note = limited, rearm_prompt(limited, to, s["cwd"])
                print(f"  {p} {sid[:8]}: still running per the exit dialog; it needs: {note}", flush=True)
            if re.match(r"(\d+\.\s*)?Exit and stop tasks\b", cur):
                sh("herdr", "pane", "send-keys", p, "Enter")
                time.sleep(1)
            elif any(re.match(r"(\d+\.\s*)?Exit and stop tasks\b", r.lstrip("❯ ").strip()) for r in rows):
                sh("herdr", "pane", "send-keys", p, "Up")  # option 1 is the top one
            else:  # unknown wording: leave the dialog for the user rather than guess
                return f"NEEDS ATTENTION: unexpected exit dialog in pane {p}; choose 'Stay' or exit by hand"
        time.sleep(0.5)
    if alive(pid):
        return "FAILED: /exit didn't stop it (left running)"
    for _ in range(20):  # only type the resume command into the pane's own shell (not a script that ran claude)
        info = (herdr("pane", "process-info", "--pane", p) or {}).get("process_info", {})
        if info.get("foreground_process_group_id") == shell:
            break
        time.sleep(0.5)
    else:
        return f"NEEDS ATTENTION: claude exited but the shell didn't get the terminal back; resume by hand: claude{'-c' if to == 'claude-c' else ''} --resume {sid}"
    envp = f"CLAUDE_CONFIG_DIR={shlex.quote(HOME + '/.claude-c')}" if to == "claude-c" else "env -u CLAUDE_CONFIG_DIR"
    cmd = f"cd {shlex.quote(s['cwd'])} && {envp} claude {' '.join(map(shlex.quote, args))} --resume {sid}"
    time.sleep(1)
    sh("herdr", "pane", "run", p, cmd)
    res = finish(p, to, cmd)
    if not res.startswith("moved"):
        return res + (f"; then send it: {note}" if note else "")
    copy_jobbar(sid, p)
    msg = note
    if msg:
        for _ in range(30):  # never type into a prompt the user has started using
            if prompt_text(p) == "" and not focused(p):
                break
            time.sleep(2)
        else:
            return res + f"; NEEDS ATTENTION: you were typing in it, send it yourself: {msg}"
        sh("herdr", "pane", "run", p, msg)
        # the "belongs to another account" dialog can wait for the first message: answer it here too
        again = finish(p, to, cmd)
        if not again.startswith("moved"):
            return res + "; after-move request: " + again
        res = again + "; " + check_rearm(p, state)
    return res


def copy_jobbar(old_sid, p):
    """jobbar's status line is keyed by session id; a "Copy to" resume gets a new id."""
    new = next((k for k, a in pane_sessions(live_sessions()).items() if a["pane_id"] == p), None)
    d = os.environ.get("JOBBAR_DIR", f"{HOME}/.cache/jobbar")
    if new and new != old_sid and os.path.exists(f"{d}/{old_sid}.json") and not os.path.exists(f"{d}/{new}.json"):
        import shutil
        shutil.copy(f"{d}/{old_sid}.json", f"{d}/{new}.json")


def check_rearm(p, old, wait_s=180):
    """Wait for the re-arm turn to finish, then compare what the new process holds with what the old one held."""
    key = lambda st: (sorted(json.dumps(c, sort_keys=True) for c in st["crons"]),
                      sorted(json.dumps([m.get("command"), m.get("ws"), m.get("description")]) for m in st["monitors"]),
                      (st["wakeup"] or {}).get("prompt"))
    want = key(old)
    n = len(old["crons"]) + len(old["monitors"]) + bool(old["wakeup"])
    t0 = time.time()
    end, busy_seen = t0 + wait_s, False
    while time.time() < end:
        time.sleep(3)
        ss = live_sessions()
        sid = next((k for k, a in pane_sessions(ss).items() if a["pane_id"] == p), None)
        if not sid:
            continue
        busy_seen |= ss[sid].get("status") == "busy"
        if ss[sid].get("status") in ("idle", "shell"):
            got = key(session_state(transcript(sid), ss[sid].get("startedAt", 0)))
            if got == want:
                return f"re-created {n}/{n} loop/cron/monitor task(s)" if n else "told it its working dir"
            if not busy_seen and time.time() - t0 < 30:
                continue  # the re-arm turn hasn't started yet (or finished between two looks)
            return (f"NEEDS ATTENTION: re-created tasks differ (crons {len(got[0])}/{len(want[0])}, monitors "
                    f"{len(got[1])}/{len(want[1])}, loop {'ok' if got[2] == want[2] else 'missing'})")
    return f"NEEDS ATTENTION: no answer to the re-arm request within {wait_s}s ({n} task(s) to re-create)"


# Dialogs Claude Code may show after the relaunch, and the answer the user chose for /balance (2026-12-11:
# auto-confirm, same as they do by hand with swap-c). A key is sent only when a fresh screen read shows that
# dialog AND the wanted line under the cursor; otherwise one arrow key, then read again.
DIALOGS = [("belongs to another account", "Copy to"),   # resume of a session owned by the other account
           ("Copy this session to", "Continue"),        # history-sharing confirmation
           ("trust this folder", "Yes"),                             # folder trust: the session already ran in this folder
           ("Stop and wait for limit to reset", "Wait here, then continue automatically")]  # resumed at a usage limit


def finish(p, to, cmd):
    settled = False
    for _ in range(120):
        time.sleep(1)
        rows = [l.strip() for l in sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "30").stdout.splitlines() if l.strip()]
        text = "\n".join(rows)
        cursor = next((r[1:].strip() for r in reversed(rows) if r.startswith("❯")), "")
        rule = [i for i, r in enumerate(rows) if set(r) <= set("▔")]  # Claude Code draws dialogs under a ▔ rule
        box = "\n".join(rows[rule[-1] + 1:]) if rule else ""  # old conversation above it never counts
        dialog = next(((d, want) for d, want in DIALOGS if d in box and "enter to confirm" in box), None)
        if dialog and cursor:
            d, want = dialog
            options = [r.lstrip("❯ ").strip() for r in box.splitlines()]
            is_want = lambda o: re.match(rf"(\d+\.\s*)?{re.escape(want)}\b", o) is not None
            idx = [i for i, o in enumerate(options) if is_want(o)]
            cur = [i for i, o in enumerate(options) if o == cursor]
            if is_want(cursor):
                sh("herdr", "pane", "send-keys", p, "Enter")
                for _ in range(10):  # never act on the next dialog until this one is gone (its default is "Go Back")
                    time.sleep(0.5)
                    if d not in sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "30").stdout:
                        break
                else:
                    return f"NEEDS ATTENTION: dialog '{d}' didn't close"
            elif idx and cur:
                sh("herdr", "pane", "send-keys", p, "Down" if idx[0] > cur[-1] else "Up")
            else:
                return f"NEEDS ATTENTION: unexpected dialog in pane: {d}"
            continue
        if "enter to confirm" in box or "esc to cancel" in box:
            continue  # some other dialog is still drawing; give it time, report on timeout
        if not box and prompt_text(p) == "":
            info = herdr("pane", "process-info", "--pane", p) or {}
            pids = [q["pid"] for q in info.get("process_info", {}).get("foreground_processes", []) if q.get("argv0") == "claude"]
            new = next((k for k, v in live_sessions().items() if pids and v["pid"] == pids[0]), None)
            if new and settled:  # same state on two reads 3s apart: no dialog was still about to draw
                acct = env_acct(pids[0])
                return f"moved (session {new[:8]})" if acct == to else f"FAILED: came back on {acct}"
            settled = bool(new)
            time.sleep(2)
            continue
        settled = False
    return f"NEEDS ATTENTION: not back at an empty prompt after 120s: {cmd}"

def plan(only=None):
    """(head, src, dst, need, movable [(s, pane, None)], skipped [(s, pane, why)]), or a string: nothing to do."""
    ranked = rank(False)
    unknown = [n for n, r, _ in ranked if r is None]
    if unknown:
        return f"no usage data yet for {', '.join(unknown)} on this machine: open one session there, then retry"
    scored = {n: sc for n, _, sc in ranked}
    total_sc = sum(scored.values())
    sessions = live_sessions()
    panes = pane_sessions(sessions)
    count = {"claude": 0, "claude-c": 0}
    for s in sessions.values():
        count[s["acct"]] += 1
    n = sum(count.values())
    if not n or not total_sc:
        return "nothing to balance (no live sessions, or both accounts exhausted)"
    want = {a: round(n * scored[a] / total_sc) for a in count}
    head = (f"windows now: claude {count['claude']}, claude-c {count['claude-c']}  ->  target: claude {want['claude']}, "
            f"claude-c {want['claude-c']}  (scores {scored['claude']:.1f} / {scored['claude-c']:.1f})")
    src = max(count, key=lambda a: count[a] - want[a])
    dst = "claude-c" if src == "claude" else "claude"
    need = count[src] - want[src]
    if need <= 1:  # within one window of target: leave it (no flapping)
        return head + "\nalready balanced"
    me = os.environ.get("CLAUDE_CODE_SESSION_ID")
    dup = {}
    for f in glob.glob(f"{HOME}/.claude/sessions/*.json"):
        try:
            d = json.load(open(f))
            if alive(d["pid"]):
                dup[d["sessionId"]] = dup.get(d["sessionId"], 0) + 1
        except (OSError, ValueError, KeyError, TypeError):
            pass
    cands, skipped = [], []
    # most recently active first: those are the windows actually burning the account's budget
    for sid, s in sorted(sessions.items(), key=lambda kv: -kv[1].get("statusUpdatedAt", 0)):
        if s["acct"] != src:
            continue
        pane = panes.get(sid)
        if only and (pane or {}).get("pane_id") not in only:
            continue
        try:
            why = ("not in a herdr pane" if pane is None else
                   "open in more than one window" if dup.get(sid, 0) > 1 else movable(s, pane, me))
        except Exception as e:
            why = f"check failed ({type(e).__name__})"
        (skipped if why else cands).append((s, pane, why))
    return head, src, dst, need, cands, skipped


def label(s, p):
    return f"{(p or {}).get('pane_id', '-'):<8} {s['sessionId'][:8]} {s.get('name', '')[:50]}"


def balance(apply, cap=None, wait_h=0, only=None):
    """One pass (wait_h=0), or a pass every minute for wait_h hours, so windows that are mid-turn or have a
    background shell are moved as soon as they become safe. Stops when balanced, when --max moves are done, or
    when only permanent blockers (loops, monitors, artifact watches, ...) are left."""
    if apply:
        lock = open(f"{CACHE}/.balance.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit(f"another --balance --apply is already running (log: {CACHE}/balance.log)")
    import signal
    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT):  # finish the moves in progress, then stop
        signal.signal(sig, lambda *_: stop.append(1))
    end, moved, first, touched, direction = time.time() + wait_h * 3600, 0, True, set(), None
    while not stop:
        r = plan(only)
        if isinstance(r, str):
            print(time.strftime("%H:%M:%S"), r, flush=True)
            return
        head, src, dst, need, cands, skipped = r
        if direction and direction != (src, dst):
            print(time.strftime("%H:%M:%S"), f"target flipped to {src} -> {dst} (usage changed); stopping instead of moving windows back", flush=True)
            return
        cands = [c for c in cands if c[1]["pane_id"] not in touched]  # one try per window per run
        pick = cands[:min(need, PER_PASS, cap - moved) if cap else min(need, PER_PASS)]
        waiting = [x for x in skipped if not x[2].startswith(PERMANENT)]
        if first or pick:
            print(time.strftime("%H:%M:%S"), head)
            print(f"move {len(pick)} of {need} wanted: {src} -> {dst}")
            for s, p, _ in pick:
                print("  ", label(s, p))
        if first:
            first = False
            if skipped:
                print(f"not movable now ({len(skipped)}; {len(waiting)} may clear later):")
                for s, p, why in skipped:
                    print("  ", label(s, p), "—", why)
            if not apply:
                print("(dry run; --apply to move" + (", --wait H to keep moving windows as they free up)" if waiting else ")"))
                return
        sys.stdout.flush()
        if pick:
            direction = (src, dst)
            touched |= {p["pane_id"] for _, p, _ in pick}
            with concurrent.futures.ThreadPoolExecutor(4) as ex:
                for (s, p, _), res in zip(pick, ex.map(lambda c: move(c[0], c[1], dst), pick)):
                    print(f"  {label(s, p)} -> {res}", flush=True)
                    moved += res.startswith("moved")
        if cap and moved >= cap:
            print(f"done: moved {moved} (--max {cap})", flush=True)
            return
        if time.time() >= end or (not waiting and not pick and len(cands) <= len(pick)):
            print(f"done: moved {moved}" + (f"; {len(waiting)} still busy at the time limit" if waiting and wait_h else ""), flush=True)
            return
        for _ in range(60):
            if stop:
                break
            time.sleep(1)
    print(time.strftime("%H:%M:%S"), f"stopped on request: moved {moved}", flush=True)

def main():
    args = sys.argv[1:]
    with_codex = "--codex" in args
    args = [a for a in args if a != "--codex"]
    if args[:1] == ["--record"]:
        acct = args[1]
        try:
            record(acct, json.load(sys.stdin))
        except (ValueError, OSError):
            pass
        scored = rank(False)
        cur = dict((n, s) for n, _, s in scored).get(acct, 0.0)
        if scored[0][0] != acct and scored[0][1] is not None and scored[0][2] > cur * MARGIN:
            print(f"→swap-{LETTER[scored[0][0]]}")
        return
    if args[:1] == ["--move"] and len(args) == 3 and args[2] in ("claude", "claude-c"):  # one pane, e.g. for tests
        sessions = live_sessions()
        sid, pane = next(((k, a) for k, a in pane_sessions(sessions).items() if a["pane_id"] == args[1]), (None, None))
        s = sessions.get(sid)
        if not (pane and s):
            sys.exit(f"no live Claude session in pane {args[1]}")
        if s["acct"] == args[2]:
            sys.exit(f"already on {args[2]}")
        end = time.time() + 3600 * float(os.environ.get("ACCT_PICK_MOVE_WAIT_H", 0))  # tests: wait for the turn to end
        last = None
        while (why := movable(s, pane, None)) and not why.startswith(PERMANENT) and time.time() < end:
            if why != last:
                print(time.strftime("%H:%M:%S"), "waiting:", why, flush=True)
                last = why
            time.sleep(5)
            s2, p2 = fresh(s["sessionId"])
            if not (s2 and p2):
                sys.exit("the session left its pane while waiting")
            s, pane = s2, p2
        return print(move(s, pane, args[2]))
    if args[:1] == ["--balance"]:
        os.makedirs(CACHE, exist_ok=True)
        try:
            cap = int(args[args.index("--max") + 1]) if "--max" in args else None
            wait_h = float(args[args.index("--wait") + 1]) if "--wait" in args else 0
        except (IndexError, ValueError):
            sys.exit("--max / --wait need a number")
        if "--detach" in args:  # keep going after the calling Claude turn ends; output -> balance.log
            log = open(f"{CACHE}/balance.log", "a")
            rest = [a for a in sys.argv[1:] if a != "--detach"]
            pid = subprocess.Popen([sys.executable, os.path.abspath(__file__), *rest], stdout=log, stderr=log,
                                   stdin=subprocess.DEVNULL, start_new_session=True,
                                   env={**os.environ, "PYTHONUNBUFFERED": "1"}).pid
            return print(f"balancing in the background (pid {pid}); log: {CACHE}/balance.log")
        only = set(args[args.index("--only") + 1].split(",")) if "--only" in args and args.index("--only") + 1 < len(args) else None
        return balance("--apply" in args, cap, wait_h, only)
    scored = rank(with_codex)
    best = scored[0][0]
    if not args:
        table(scored)
    elif args[0] == "--best":
        print(LETTER[best])
    elif args[0] == "--swap":
        os.execvp("python3", ["python3", f"{HOME}/.claude/scripts/swap.py", LETTER[best], *args[1:]])
    elif args[0] == "--run":
        if best == "codex":
            os.execvp("codex", ["codex", *args[1:]])
        env = dict(os.environ)
        env.pop("CLAUDE_CONFIG_DIR", None)
        if best == "claude-c":
            env["CLAUDE_CONFIG_DIR"] = f"{HOME}/.claude-c"
        print(f"starting on {best}", file=sys.stderr)
        os.execvpe("claude", ["claude", *args[1:]], env)
    else:
        sys.exit(__doc__)


def selftest_state():
    """session_state on a synthetic transcript: what a move must re-create, and what it must not resurrect."""
    import tempfile
    t0 = time.time() - 600
    ts = lambda k: datetime.datetime.fromtimestamp(t0 + k, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    use = lambda k, i, name, inp: {"timestamp": ts(k), "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}
    res = lambda k, i, r, cwd="/w": {"timestamp": ts(k), "cwd": cwd, "toolUseResult": r, "message": {"content": [{"type": "tool_result", "tool_use_id": i}]}}
    note = lambda k, tid: {"timestamp": ts(k), "message": {"content": [{"type": "text", "text": f"<task-notification><task-id>{tid}</task-id><status>completed</status></task-notification>"}]}}
    recs = [use(1, "u1", "CronCreate", {"cron": "*/5 * * * *", "prompt": "keep", "recurring": True}), res(2, "u1", {"id": "c1", "recurring": True}),
            use(3, "u2", "CronCreate", {"cron": "*/7 * * * *", "prompt": "deleted"}), res(4, "u2", {"id": "c2", "recurring": True}),
            use(5, "u3", "CronDelete", {"id": "c2"}), res(6, "u3", {}),
            use(10, "m1", "Monitor", {"command": "tail -f a", "description": "live"}), res(11, "m1", {"taskId": "t1", "timeoutMs": 1800000}),
            use(12, "m2", "Monitor", {"command": "tail -f b", "description": "ended"}), res(13, "m2", {"taskId": "t2", "timeoutMs": 1800000}),
            note(14, "t2"),
            use(15, "w1", "ScheduleWakeup", {"delaySeconds": 900, "prompt": "loop"}),
            res(16, "w1", {"scheduledFor": (t0 + 916) * 1000}, cwd="/w/sub")]
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        f.write("\n".join(json.dumps(r) for r in recs))
    st = session_state(f.name, int(t0 * 1000))
    os.unlink(f.name)
    assert [c["prompt"] for c in st["crons"]] == ["keep"], st["crons"]
    assert [m["description"] for m in st["monitors"]] == ["live"], st["monitors"]
    assert st["wakeup"]["prompt"] == "loop" and st["cwd"] == "/w/sub"
    msg = rearm_prompt(st, "claude-c", "/w")
    assert "\n" not in msg and "cd /w/sub" in msg and '"keep"' in msg and "tail -f a" in msg and "deleted" not in msg
    assert rearm_prompt({**st, "crons": [], "monitors": [], "wakeup": None}, "claude", "/w/sub") is None
    rows = ["Background work is running", "The following will stop when you exit:", "monitor · live",
            "scheduled task · wakes in 10m · loop", "❯ 1. Exit and stop tasks", "2. Move to background and exit", "3. Stay"]
    lim, unk = exit_dialog_filter(rows, st)  # cron "keep" not listed: stopped from the menu -> not re-created
    assert unk is None and lim["crons"] == [] and len(lim["monitors"]) == 1 and lim["wakeup"]
    assert exit_dialog_filter(rows[:2] + ["shell · npm run dev"] + rows[4:], st) == (None, "shell · npm run dev")


def selftest():
    selftest_state()
    w = lambda c: f"/bin/zsh -c source /x/shell-snapshots/s.sh && eval '{c}' < /dev/null && pwd -P >| /tmp/c-cwd"
    mon = "x=$(kubectl get pods 2>/dev/null)\nwhile true; do echo 'a b'; sleep 5; done"
    shown = mon.replace("\n", "\\012").replace("'", "'\"'\"'")
    assert bg_shells([w(shown)], [mon]) == []                      # the monitor itself
    assert bg_shells([w(shown), w(shown)], [mon]) == [w(shown)]    # a same-command background shell is still a shell
    assert bg_shells([w("npm run dev")], [mon]) == [w("npm run dev")]
    assert bg_shells([w(mon.replace("\n", "\\012").replace("'", "'\\''"))], [mon]) == []
    now = 1_800_000_000
    assert window(40, now + 100, WEEK, now) == (40.0, 100)
    assert window(40, now - 1, WEEK, now) == (0.0, WEEK)  # reset passed → empty
    w = lambda u, r: {"seven_day": {"used_percentage": u, "resets_at": r}}
    T, N = now, now + WEEK
    assert merge(w(50, T), w(30, T)) == w(50, T)  # stale session can't lower
    assert merge(w(50, T), w(60, T)) == w(60, T)
    assert merge(w(50, T), w(30, T - 60)) == w(50, T)  # reset jitter: same window
    assert merge(w(50, T), w(5, N)) == w(5, N)   # new window replaces
    assert merge(w(5, N), w(90, T)) == w(5, N)   # old window ignored
    assert score((60, 86400, 10, 0)) > score((20, 6 * 86400, 10, 0))  # 40% left/1d beats 80% left/6d
    assert score((10, 86400, 95, 0)) == 0  # 5h exhausted
    global CACHE
    import tempfile
    CACHE = tempfile.mkdtemp()
    record("claude", {"rate_limits": {"five_hour": {"used_percentage": 9, "resets_at": time.time() + 99 * 3600}}})
    assert load("claude") is None  # impossible future reset ignored
    print("selftest ok")


if __name__ == "__main__":
    selftest() if sys.argv[1:] == ["--selftest"] else main()
