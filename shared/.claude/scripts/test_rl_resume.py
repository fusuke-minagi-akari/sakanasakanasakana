#!/usr/bin/env python3
"""Self-check for rl_resume.py: python3 test_rl_resume.py  (prints "ok"; never touches real sessions).

Runs against a throwaway $HOME with synthetic Claude transcripts and Codex rollouts; herdr, notifications and
process spawning are stubbed, so only the detection / scheduling / state logic is exercised."""
import io, json, os, sys, tempfile, time

sys.dont_write_bytecode = True  # keep the dotfiles checkout free of __pycache__

TMP = tempfile.mkdtemp(prefix="rl-resume-test-")
os.environ["HOME"] = TMP
os.environ.pop("RL_NOW", None)
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import rl_resume as r  # noqa: E402  (HOME must point at TMP before import)

PROJ = f"{TMP}/.claude/projects/-x"
os.makedirs(PROJ)
os.makedirs(f"{TMP}/.claude/sessions")
os.makedirs(r.DIR, exist_ok=True)
NOW0 = int(time.time()) - 86400  # fixtures are a day old: well inside HORIZON whenever this runs
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
T0, T_BEFORE, T_LATER = iso(NOW0), iso(NOW0 - 1), iso(NOW0 + 7000)
RESET = NOW0 + 6000


def sid(n):
    return f"{n:08d}-0000-0000-0000-000000000000"


def user(s, text, ts=T_BEFORE, entry="cli", **kw):
    return {"type": "user", "sessionId": s, "timestamp": ts, "entrypoint": entry, "cwd": "/tmp",
            "message": {"role": "user", "content": text}, **kw}


def asst(s, text="ok", ts=T0, entry="cli", **kw):
    return {"type": "assistant", "sessionId": s, "timestamp": ts, "entrypoint": entry, "cwd": "/tmp",
            "uuid": f"u-{s[:8]}-{ts}", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}, **kw}


def limit(s, entry="cli", error="rate_limit", text="You've hit your 5-hour limit · resets 5:50pm", reset=RESET, **kw):
    q = {"quotaLimits": {"resetsAt": reset}} if reset else {}
    return asst(s, text, entry=entry, isApiErrorMessage=True, error=error, **q, **kw)


def transcript(n, *rows, pad=0):
    path = f"{PROJ}/{sid(n)}.jsonl"
    with open(path, "w") as f:
        for d in rows:
            f.write(json.dumps(d, separators=(",", ":")) + "\n")  # compact, as Claude Code writes
        for _ in range(pad):  # non-conversation lines (cost-state etc.) after the conversation
            f.write(json.dumps({"type": "cost-state", "blob": "x" * 1000}, separators=(",", ":")) + "\n")
    return path


def check(cond, what):
    if not cond:
        raise AssertionError(what)


# ---------- claude_stuck ----------
s1 = sid(1)
p = transcript(1, user(s1, "go"), limit(s1))
st = r.claude_stuck(p)
check(st and st["id"] == s1 and st["reset"] == RESET and not st["headless"], f"plain limit: {st}")
check(st["at"] == float(NOW0), f"timestamps are UTC: {st['at']} != {NOW0}")

p = transcript(2, user(sid(2), "go"), limit(sid(2)),
               user(sid(2), "<local-command-caveat>Caveat</local-command-caveat>"),
               user(sid(2), "<command-name>/usage</command-name>"), user(sid(2), "<local-command-stdout>x</local-command-stdout>"),
               user(sid(2), "meta", isMeta=True))
check(r.claude_stuck(p), "slash commands typed after the limit must not hide it")

p = transcript(3, user(sid(3), "go"), limit(sid(3)), user(sid(3), "continue"), asst(sid(3), "done", ts=T_LATER))
check(r.claude_stuck(p) is None, "a later real turn clears it")

p = transcript(4, user(sid(4), "go"), limit(sid(4), entry="sdk-cli"))
check(r.claude_stuck(p)["headless"], "-p run is headless")

p = transcript(5, user(sid(5), "go"), asst(sid(5)), limit(sid(5), isSidechain=True))
check(r.claude_stuck(p) is None, "a subagent's (sidechain) limit is not the session's")

p = transcript(6, user(sid(6), "go"), limit(sid(6), error="server_error", text="API Error: computer went to sleep", reset=None))
check(r.claude_stuck(p) is None, "non-limit server errors (sleep) are ignored")

p = transcript(7, user(sid(7), "go"), limit(sid(7), error="server_error", text="API Error: Overloaded", reset=None))
check(r.claude_stuck(p) and r.claude_stuck(p)["reset"] is None, "529 overload counts, no reset time")

p = transcript(8, user(sid(8), "go"), limit(sid(8)), pad=700)  # conversation outside the 512 KB tail
check(r.claude_stuck(p), "falls back to the whole file when the tail has no conversation")

p = transcript(9, user(sid(9), "go"), asst(sid(9), "fine"))
check(r.claude_stuck(p) is None, "a healthy session is not stuck")

# ---------- forks: the copy carries on, never revive the original ----------
s10, s11 = sid(10), sid(11)
transcript(10, user(s10, "go"), limit(s10))
transcript(11, dict(user(s11, "go"), forkedFrom={"sessionId": s10, "messageUuid": "m"}), limit(s11))
ids = {s["id"] for s in r.scan(time.time())}
check(s10 not in ids and s11 in ids, f"fork supersedes original: {ids}")
check(sid(1) in ids and sid(3) not in ids and sid(6) not in ids, f"scan picks the right ones: {ids}")

# scan cache: unchanged file is not re-read; a changed one is
calls = []
orig = r.claude_stuck
r.claude_stuck = lambda f: calls.append(f) or orig(f)
r.scan(time.time())
check(not calls, f"unchanged files come from the cache: {len(calls)} re-read")
p = transcript(1, user(s1, "go"), limit(s1), user(s1, "continue"), asst(s1, "back", ts=T_LATER))
os.utime(p, (time.time(), time.time() + 5))
ids = {s["id"] for s in r.scan(time.time())}
r.claude_stuck = orig
check(calls == [p] and s1 not in ids, f"changed file is re-read and clears: {calls}")

# ---------- codex ----------
CDX = f"{TMP}/.codex/sessions/2026/12/12"
os.makedirs(CDX)


def rollout(name, originator, *events):
    path = f"{CDX}/{name}.jsonl"
    with open(path, "w") as f:
        f.write(json.dumps({"timestamp": T0, "type": "session_meta",
                            "payload": {"id": name, "cwd": "/tmp", "originator": originator}}, separators=(",", ":")) + "\n")
        for e in events:
            f.write(json.dumps({"timestamp": T0, "type": "event_msg", "payload": e}, separators=(",", ":")) + "\n")
    return path


started = {"type": "task_started", "turn_id": "t1"}
tc = {"type": "token_count", "rate_limits": {"primary": {"used_percent": 100.0, "window_minutes": 10080, "resets_at": RESET},
                                              "secondary": {"used_percent": 40.0, "resets_at": RESET - 999}}}
fail = {"type": "task_complete", "turn_id": "t1", "error": {"message": "You've hit your usage limit.",
                                                            "codex_error_info": "usage_limit_exceeded"}}
c = r.codex_stuck(rollout("c1", "codex-tui", started, tc, fail))
check(c and c["reset"] == RESET and not c["headless"] and c["at"] == float(NOW0), f"codex tui limit: {c}")
check(r.codex_stuck(rollout("c2", "codex_exec", started, fail))["headless"], "codex exec is headless")
check(r.codex_stuck(rollout("c3", "codex-tui", started, fail, {"type": "task_started", "turn_id": "t2"})) is None,
      "a later turn clears codex")
check(r.codex_stuck(rollout("c4", "codex-tui", started, {"type": "task_complete", "turn_id": "t1"})) is None,
      "a clean codex turn is not stuck")
check(r.codex_stuck(rollout("c5", "codex-tui", started, {"type": "task_complete", "error": {"codex_error_info": "sandbox_error"}})) is None,
      "other codex errors are ignored")

# codex TUI detection: flags allowed, exec / app-server not
r.ap.sh = lambda *cmd, timeout=20: type("R", (), {"stdout": {
    "ps": "11 /opt/bin/codex -m gpt\n12 /opt/bin/codex exec resume x\n13 /x/codex app-server --listen\n",
    "lsof": "p11\nfcwd\nn/tmp\n"}[cmd[0]]})()
check(r.codex_tui_in("/tmp") and not r.codex_tui_in("/elsewhere"), "codex TUI found by cwd, with flags")

# ---------- due(): grace, wake, backoff ----------
r.WAKE = 0
inter = {"kind": "claude", "headless": False, "reset": RESET, "at": 0}
head = {"kind": "claude", "headless": True, "reset": RESET, "at": 0}
check(r.due(inter, {}, 0) == RESET + 300, "interactive: 5 min for Claude's own auto-continue")
check(r.due(head, {}, 0) == RESET + 60, "headless: 1 min")
r.WAKE = RESET + 10_000
check(r.due(inter, {}, 0) == RESET + 10_300, "slept through the reset: grace counts from the wake")
r.WAKE = 0
check(r.due({**head, "reset": None, "at": 1000}, {}, 0) == 1900, "no reset time: 15 min after the error")
check(r.due(head, {"tries": 1, "last": RESET}, 0) == RESET + 900, "after 1 try: +15 min")
check(r.due(head, {"tries": 7, "last": RESET}, 0) == RESET + 4 * 3600, "backoff capped at 4 h")

# ---------- hook ----------
for env, rec_sid, want in ((f"{TMP}/.claude-c/", sid(20), "claude-c"), ("", sid(21), "claude")):
    os.environ["CLAUDE_CONFIG_DIR"] = env
    os.environ["RL_RESUME"] = "0" if rec_sid == sid(21) else ""
    sys.stdin = io.StringIO(json.dumps({"session_id": rec_sid}))
    r.hook()
    rec = r.hook_rec(rec_sid)
    check(rec.get("acct") == want and rec.get("optout") == (rec_sid == sid(21)), f"hook record: {rec}")
for bad in ("../../etc/passwd", "not json"):
    sys.stdin = io.StringIO(bad if bad == "not json" else json.dumps({"session_id": bad}))
    r.hook()  # must not raise
check(sorted(os.listdir(r.ACCTS)) == sorted(f"{x}.json" for x in (sid(20), sid(21))), "bad hook input writes nothing")
os.environ.pop("CLAUDE_CONFIG_DIR"); os.environ.pop("RL_RESUME")

# ---------- tick: state machine with stubbed actions ----------
acts, notes = [], []
r.notify = notes.append
reply = {}
r.act_claude = lambda s, dry: acts.append(s["id"]) or reply.get(s["id"], "continued in pane p")
r.act_codex = lambda s, dry: acts.append(s["id"]) or "continued in codex pane p"
r.PER_TICK = 100
now = RESET + 4000
os.environ["RL_NOW"] = str(now)
reply[sid(4)] = "NOTICE: headless run stopped at a limit; launched with RL_RESUME=0, so not rerun"
reply[sid(7)] = "wait: busy"
with open(r.SKIP_FILE, "w") as f:
    f.write(f"{sid(2)}\ncwd:/tmp/never\n")
r.tick(False)
state = json.load(open(r.STATE))
check(sid(2) not in acts, "skip file by id")
check(sid(4) in acts and state[sid(4)]["gave_up"], "NOTICE is final")
check(sid(7) in acts and state[sid(7)].get("tries", 0) == 0, "a 'wait' isn't a try")
check(state[sid(8)]["tries"] == 1, "acted sessions count a try")
check(any("NOTICE" in n for n in notes), "NOTICE is notified")

acts.clear()
r.tick(False)  # same clock: everything acted on is in backoff now
check(acts == [sid(7)], f"no repeat inside the backoff (only the waiting one retried): {acts}")

acts.clear()
os.environ["RL_NOW"] = str(now + 901)
r.tick(False)
check(sid(8) in acts and json.load(open(r.STATE))[sid(8)]["tries"] == 2, "retried after the backoff")
check(sid(4) not in acts, "a NOTICE is never retried")

# a 'wait' that lasts > 30 min is told once
acts.clear(); notes.clear()
os.environ["RL_NOW"] = str(now + 901 + 1801)
r.tick(False)
r.tick(False)
check(sum("can't be continued yet" in n for n in notes) == 1, f"long wait told once: {notes}")

# skip by cwd prefix
with open(r.SKIP_FILE, "w") as f:
    f.write("cwd:/tmp\n")
acts.clear()
os.environ["RL_NOW"] = str(now + 99999)
r.tick(False)
check(acts == [], f"cwd: skip covers everything under it: {acts}")
check(r.under("/tmp/a", "/tmp") and r.under("/tmp", "/tmp/") and not r.under("/tmpfoo", "/tmp"), "cwd: is a path, not a string prefix")
open(r.SKIP_FILE, "w").close()

# give up after MAX_TRIES
r.MAX_TRIES = 2
st8 = json.load(open(r.STATE))
st8[sid(8)].update(tries=2)
json.dump(st8, open(r.STATE, "w"))
acts.clear(); notes.clear()
r.tick(False)
check(sid(8) not in acts and json.load(open(r.STATE))[sid(8)]["gave_up"]
      and any("gave up" in n and sid(8)[:8] in n for n in notes), "gives up after MAX_TRIES and says so")

# a resolved session leaves the state
transcript(8, user(sid(8), "go"), limit(sid(8)), user(sid(8), "continue"), asst(sid(8), "back", ts=T_LATER))
os.utime(f"{PROJ}/{sid(8)}.jsonl", (time.time(), time.time() + 9))
r.tick(False)
check(sid(8) not in json.load(open(r.STATE)), "cleared once it ran again")

# PER_TICK cap
r.PER_TICK, r.MAX_TRIES = 1, 8
json.dump({}, open(r.STATE, "w"))
acts.clear()
r.tick(False)
check(len([a for a in acts if a != sid(7)]) == 1, f"at most PER_TICK actions per tick: {acts}")

# dry run changes nothing
before = open(r.STATE).read()
acts.clear()
os.environ["RL_NOW"] = str(now + 999999)
r.tick(True)
check(open(r.STATE).read() == before, "--dry leaves state alone")

# a second tick while one runs does nothing (lock)
import fcntl  # noqa: E402
held = open(f"{r.DIR}/lock", "w")
fcntl.flock(held, fcntl.LOCK_EX)
acts.clear()
r.tick(False)
check(acts == [], "overlapping tick backs off")
import shutil  # noqa: E402
shutil.rmtree(TMP)
print("ok")
