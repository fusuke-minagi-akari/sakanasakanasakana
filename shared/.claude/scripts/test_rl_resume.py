#!/usr/bin/env python3
"""rl_resume.py の自己チェック。python3 test_rl_resume.py で動かす（"ok" と出る。本物のセッションには触らない）。

使い捨ての $HOME に、合成した Claude の transcript と Codex の rollout を置いて動かす。herdr、通知、
プロセスの起動はスタブにしてあるので、試すのは検出・スケジュール・状態の処理だけ。"""
import io, json, os, sys, tempfile, time

sys.dont_write_bytecode = True  # dotfiles の checkout に __pycache__ を作らない

TMP = tempfile.mkdtemp(prefix="rl-resume-test-")
os.environ["HOME"] = TMP
os.environ.pop("RL_NOW", None)
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import rl_resume as r  # noqa: E402  （import の前に HOME を TMP に向けておく）

PROJ = f"{TMP}/.claude/projects/-x"
os.makedirs(PROJ)
os.makedirs(f"{TMP}/.claude/sessions")
os.makedirs(r.DIR, exist_ok=True)
NOW0 = int(time.time()) - 86400  # fixture は 1 日前のもの。いつ動かしても HORIZON に十分収まる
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
            f.write(json.dumps(d, separators=(",", ":")) + "\n")  # Claude Code と同じ詰めた書式
        for _ in range(pad):  # 会話のあとに、会話でない行（cost-state など）を足す
            f.write(json.dumps({"type": "cost-state", "blob": "x" * 1000}, separators=(",", ":")) + "\n")
    return path


def check(cond, what):
    if not cond:
        raise AssertionError(what)


# ---------- claude_stuck ----------
s1 = sid(1)
p = transcript(1, user(s1, "go"), limit(s1))
st = r.claude_stuck(p)
check(st and st["id"] == s1 and st["reset"] == RESET and not st["headless"], f"ふつうの制限: {st}")
check(st["at"] == float(NOW0), f"タイムスタンプは UTC: {st['at']} != {NOW0}")

p = transcript(2, user(sid(2), "go"), limit(sid(2)),
               user(sid(2), "<local-command-caveat>Caveat</local-command-caveat>"),
               user(sid(2), "<command-name>/usage</command-name>"), user(sid(2), "<local-command-stdout>x</local-command-stdout>"),
               user(sid(2), "meta", isMeta=True))
check(r.claude_stuck(p), "制限のあとに打ったスラッシュコマンドで制限が隠れてはいけない")

p = transcript(3, user(sid(3), "go"), limit(sid(3)), user(sid(3), "continue"), asst(sid(3), "done", ts=T_LATER))
check(r.claude_stuck(p) is None, "あとの本物のターンで記録が消える")

p = transcript(4, user(sid(4), "go"), limit(sid(4), entry="sdk-cli"))
check(r.claude_stuck(p)["headless"], "-p の実行は headless")

p = transcript(5, user(sid(5), "go"), asst(sid(5)), limit(sid(5), isSidechain=True))
check(r.claude_stuck(p) is None, "subagent（sidechain）の制限はセッションの制限ではない")

p = transcript(6, user(sid(6), "go"), limit(sid(6), error="server_error", text="API Error: computer went to sleep", reset=None))
check(r.claude_stuck(p) is None, "制限でないサーバーエラー（スリープ）は無視する")

p = transcript(7, user(sid(7), "go"), limit(sid(7), error="server_error", text="API Error: Overloaded", reset=None))
check(r.claude_stuck(p) and r.claude_stuck(p)["reset"] is None, "529 overload は数える。リセット時刻は無い")

p = transcript(8, user(sid(8), "go"), limit(sid(8)), pad=700)  # 会話が末尾 512 KB の外にある
check(r.claude_stuck(p), "末尾に会話が無ければファイル全体を読む")

p = transcript(9, user(sid(9), "go"), asst(sid(9), "fine"))
check(r.claude_stuck(p) is None, "正常なセッションは止まっていない")

# ---------- fork: コピーが続きを担う。元のセッションは再開しない ----------
s10, s11 = sid(10), sid(11)
transcript(10, user(s10, "go"), limit(s10))
transcript(11, dict(user(s11, "go"), forkedFrom={"sessionId": s10, "messageUuid": "m"}), limit(s11))
ids = {s["id"] for s in r.scan(time.time())}
check(s10 not in ids and s11 in ids, f"fork が元のセッションに取って代わる: {ids}")
check(sid(1) in ids and sid(3) not in ids and sid(6) not in ids, f"scan が正しいセッションを拾う: {ids}")

# scan のキャッシュ: 変わっていないファイルは読み直さない。変わったファイルは読み直す
calls = []
orig = r.claude_stuck
r.claude_stuck = lambda f: calls.append(f) or orig(f)
r.scan(time.time())
check(not calls, f"変わっていないファイルはキャッシュから取る: {len(calls)} 件読み直した")
p = transcript(1, user(s1, "go"), limit(s1), user(s1, "continue"), asst(s1, "back", ts=T_LATER))
os.utime(p, (time.time(), time.time() + 5))
ids = {s["id"] for s in r.scan(time.time())}
r.claude_stuck = orig
check(calls == [p] and s1 not in ids, f"変わったファイルは読み直して記録が消える: {calls}")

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
check(c and c["reset"] == RESET and not c["headless"] and c["at"] == float(NOW0), f"codex TUI の制限: {c}")
check(r.codex_stuck(rollout("c2", "codex_exec", started, fail))["headless"], "codex exec は headless")
check(r.codex_stuck(rollout("c3", "codex-tui", started, fail, {"type": "task_started", "turn_id": "t2"})) is None,
      "あとのターンで codex の記録が消える")
check(r.codex_stuck(rollout("c4", "codex-tui", started, {"type": "task_complete", "turn_id": "t1"})) is None,
      "正常に終わった codex のターンは止まっていない")
check(r.codex_stuck(rollout("c5", "codex-tui", started, {"type": "task_complete", "error": {"codex_error_info": "sandbox_error"}})) is None,
      "ほかの codex エラーは無視する")

# codex TUI の検出: フラグ付きは TUI。exec / app-server は TUI ではない
r.ap.sh = lambda *cmd, timeout=20: type("R", (), {"stdout": {
    "ps": "11 /opt/bin/codex -m gpt\n12 /opt/bin/codex exec resume x\n13 /x/codex app-server --listen\n",
    "lsof": "p11\nfcwd\nn/tmp\n"}[cmd[0]]})()
check(r.codex_tui_in("/tmp") and not r.codex_tui_in("/elsewhere"), "フラグ付きでも codex TUI を cwd で見つける")

# ---------- due(): 猶予、スリープ復帰、backoff ----------
r.WAKE = 0
inter = {"kind": "claude", "headless": False, "reset": RESET, "at": 0}
head = {"kind": "claude", "headless": True, "reset": RESET, "at": 0}
check(r.due(inter, {}, 0) == RESET + 300, "対話型: Claude 自身の自動再開のために 5 分待つ")
check(r.due(head, {}, 0) == RESET + 60, "headless: 1 分")
r.WAKE = RESET + 10_000
check(r.due(inter, {}, 0) == RESET + 10_300, "リセットの間スリープしていた: 猶予は復帰した時刻から数える")
r.WAKE = 0
check(r.due({**head, "reset": None, "at": 1000}, {}, 0) == 1900, "リセット時刻が無い: エラーの 15 分後")
check(r.due(head, {"tries": 1, "last": RESET}, 0) == RESET + 1800, "1 回試したあと: +30 分")
check(r.due(head, {"tries": 7, "last": RESET}, 0) == RESET + 1800, "何回目でも 30 分おき")

# ---------- ウィンドウが閉じている対話型: タブを開かず待つ ----------
herdr_calls = []
r.ap.herdr = lambda *a: herdr_calls.append(a) or {}
r.spawn = lambda *a: herdr_calls.append(a)
real_sh, r.ap.sh = r.ap.sh, lambda *cmd, timeout=20: herdr_calls.append(cmd) if cmd[0] == "herdr" else type("R", (), {"stdout": ""})()
for act, k in ((r.act_claude, "claude"), (r.act_codex, "codex")):
    res = act({"kind": k, "id": sid(30), "cwd": "/tmp", "headless": False, "reset": RESET, "text": "x"}, False)
    check(res.startswith("wait: ") and "resume" in res, f"{k}: 閉じていたら待つ: {res}")
check(not any("create" in c or "run" in c for c in herdr_calls) and all(c[:2] == ("agent", "list") for c in herdr_calls),
      f"タブもプロセスも作らない: {herdr_calls}")
r.ap.sh = real_sh

# ---------- hook ----------
for env, rec_sid, want in ((f"{TMP}/.claude-c/", sid(20), "claude-c"), ("", sid(21), "claude"), (f"{TMP}/.claude-c2", sid(22), "claude-c2")):
    os.environ["CLAUDE_CONFIG_DIR"] = env
    os.environ["RL_RESUME"] = "0" if rec_sid == sid(21) else ""
    sys.stdin = io.StringIO(json.dumps({"session_id": rec_sid}))
    r.hook()
    rec = r.hook_rec(rec_sid)
    check(rec.get("acct") == want and rec.get("optout") == (rec_sid == sid(21)), f"hook の記録: {rec}")
for bad in ("../../etc/passwd", "not json"):
    sys.stdin = io.StringIO(bad if bad == "not json" else json.dumps({"session_id": bad}))
    r.hook()  # 例外を出してはいけない
check(sorted(os.listdir(r.ACCTS)) == sorted(f"{x}.json" for x in (sid(20), sid(21), sid(22))), "hook への不正な入力では何も書かない")
os.environ.pop("CLAUDE_CONFIG_DIR"); os.environ.pop("RL_RESUME")

# ---------- tick: 動作をスタブにした状態遷移 ----------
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
check(sid(2) not in acts, "skip ファイルで id を外す")
check(sid(4) in acts and state[sid(4)]["gave_up"], "NOTICE で終わりになる")
check(sid(7) in acts and state[sid(7)].get("tries", 0) == 0, "'wait' は試行に数えない")
check(state[sid(8)]["tries"] == 1, "動いたセッションは試行を 1 回数える")
check(any("NOTICE" in n for n in notes), "NOTICE は通知する")

acts.clear()
r.tick(False)  # 同じ時刻: 動いたものはすべて backoff 中
check(acts == [sid(7)], f"backoff 中は繰り返さない（待っていたものだけやり直す）: {acts}")

acts.clear()
os.environ["RL_NOW"] = str(now + 1801)
r.tick(False)
check(sid(8) in acts and json.load(open(r.STATE))[sid(8)]["tries"] == 2, "backoff のあとでやり直す")
check(sid(4) not in acts, "NOTICE はやり直さない")

# 30 分を超えて続く 'wait' は 1 回だけ知らせる
acts.clear()  # notes は消さない。上の now + 1801 の tick で、もう知らせている
os.environ["RL_NOW"] = str(now + 1801 + 1801)
r.tick(False)
r.tick(False)
check(sum("まだ続けられない" in n for n in notes) == 1, f"長い待ちは 1 回だけ知らせる: {notes}")

# cwd の前方一致で外す
with open(r.SKIP_FILE, "w") as f:
    f.write("cwd:/tmp\n")
acts.clear()
os.environ["RL_NOW"] = str(now + 99999)
r.tick(False)
check(acts == [], f"cwd: の skip は配下をすべて外す: {acts}")
check(r.under("/tmp/a", "/tmp") and r.under("/tmp", "/tmp/") and not r.under("/tmpfoo", "/tmp"), "cwd: は文字列の前方一致ではなくパスとして比べる")
open(r.SKIP_FILE, "w").close()

# MAX_TRIES 回でやめる
r.MAX_TRIES = 2
st8 = json.load(open(r.STATE))
st8[sid(8)].update(tries=2)
json.dump(st8, open(r.STATE, "w"))
acts.clear(); notes.clear()
r.tick(False)
check(sid(8) not in acts and json.load(open(r.STATE))[sid(8)]["gave_up"]
      and any("あきらめた" in n and sid(8)[:8] in n for n in notes), "MAX_TRIES 回であきらめて、そう知らせる")

# 解決したセッションは状態から消える
transcript(8, user(sid(8), "go"), limit(sid(8)), user(sid(8), "continue"), asst(sid(8), "back", ts=T_LATER))
os.utime(f"{PROJ}/{sid(8)}.jsonl", (time.time(), time.time() + 9))
r.tick(False)
check(sid(8) not in json.load(open(r.STATE)), "再び動いたら記録が消える")

# PER_TICK の上限
r.PER_TICK, r.MAX_TRIES = 1, 8
json.dump({}, open(r.STATE, "w"))
acts.clear()
r.tick(False)
check(len([a for a in acts if a != sid(7)]) == 1, f"1 回の tick で動くのは PER_TICK 件まで: {acts}")

# dry run では何も変えない
before = open(r.STATE).read()
acts.clear()
os.environ["RL_NOW"] = str(now + 999999)
r.tick(True)
check(open(r.STATE).read() == before, "--dry は状態に触らない")

# tick の実行中に 2 つ目の tick が来ても何もしない（lock）
import fcntl  # noqa: E402
held = open(f"{r.DIR}/lock", "w")
fcntl.flock(held, fcntl.LOCK_EX)
acts.clear()
r.tick(False)
check(acts == [], "重なった tick は引き下がる")
import shutil  # noqa: E402
shutil.rmtree(TMP)
print("ok")
