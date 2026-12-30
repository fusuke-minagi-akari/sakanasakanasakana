#!/usr/bin/env python3
"""Claude の仕事を、週の残り枠に応じて claude (a)・claude-c (c)・claude-c2 (c2) … のアカウントに振り分ける。Codex (x) は任意。
アカウント = claude (~/.claude) と、ログイン済みの ~/.claude-c* すべて (claude-c.sh <名前> で作る)。

usage: acct_pick.py                    表とおすすめを出す
       acct_pick.py --best             文字だけ出す (a|c|c2…[|x])
       acct_pick.py --record ACCT      statusline 用。stdin の rate_limits を ACCT のキャッシュに混ぜ、"→swap-c" のヒントを出す
       acct_pick.py --codex ...        Codex も候補に入れる (table/--best/--swap/--run)
       acct_pick.py --swap ...         swap.py <best> を exec する (残りの引数はそのまま渡す)
       acct_pick.py --run ...          一番よいアカウントで claude / claude-c / claude-c2 … を exec する (残りの引数はそのまま渡す)
       acct_pick.py --move PANE claude|claude-c|claude-c2…    herdr のペイン 1 つの Claude を移す (安全確認は同じ)
       acct_pick.py --balance [--apply] [--max N] [--wait HOURS] [--detach] [--only PANE,PANE]
                    ほかの Claude ウィンドウ (herdr のペイン) をアカウント間で移す計画を出す (dry run)、または実際に移す。
                    --wait: 続けて動き、ウィンドウが空いたら (ターン終了など) 移す。--detach: バックグラウンドで動く
                    (ログ: balance.log)。--only: このペインだけを対象にする (段階的な展開やテスト用)

データ: statusline が描画されるたびに、そのセッションの rate_limits が --record に渡る。各セッションは自分の最後の
API 呼び出しの数字を出すので、古いウィンドウは古い数字を出す。そのためキャッシュはリセット枠ごとに一番高い used% を
残す (枠の中では使用量は増えるだけ)。アカウントの数字は、この機械でそのアカウントが最後に動いたセッションの時点のもの。
Codex: 一番新しい ~/.codex/sessions の transcript から rate_limits を読む。

スコア = 週の残り % / 週のリセットまでの日数 (「1 日あたりまだ使える %」)。リセット時に残りは消えるので、
早くリセットされる枠から先に使う。5h 枠を 90% 以上使ったアカウントはスコア 0。

--balance: アカウントごとのウィンドウ数の目標 = スコアの比率。再起動しても確実に安全なウィンドウだけを移す
(movable() を参照)。各ウィンドウはそのペインで /exit し、同じペインで別のアカウントとして resume する。
"""
import concurrent.futures, datetime, fcntl, glob, json, os, re, shlex, signal, subprocess, sys, time

HOME = os.path.expanduser("~")
CACHE = f"{HOME}/.claude/cache/acct-usage"
WEEK, FIVE_H = 7 * 86400, 5 * 3600
MARGIN = 1.3  # 最良のスコアが今より 30% 高いときだけヒントを出す。ヒントがちらつかないようにするため
# ウィンドウのターンが終わってからこれだけ経っている必要がある (先に利用者が読んだり答えたりできるように。テスト用に env で上書き可)
IDLE_S = int(os.environ.get("ACCT_PICK_IDLE_S", 90))
# 移すたびに、新しいアカウントがウィンドウの文脈全体を 1 回読み直す (そちらには prompt cache がない)。だから少しずつ移す
PER_PASS = 3
# プロセスが生きている間は消えない理由。--wait はこれらのウィンドウを待たない
PERMANENT = ("this window", "not in a herdr pane", "open in more than one", "not started from", "launch args",
             "transcript not found", "used ", "published/watches")


def accounts():
    """この機械の Claude アカウント: claude と、ログイン済みの ~/.claude-c* (claude-c, claude-c2, ...)。"""
    out = ["claude"]
    for d in sorted(glob.glob(f"{HOME}/.claude-c*")):
        try:
            if os.path.isdir(d) and json.load(open(f"{d}/.claude.json"))["oauthAccount"]["emailAddress"]:
                out.append(os.path.basename(d)[1:])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return out


def acct_of_dir(cfg):
    """CLAUDE_CONFIG_DIR の値 -> アカウント名。~/.claude-c* 以外 (空・~/.claude) は claude。"""
    cfg = (cfg or "").rstrip("/")
    return os.path.basename(cfg)[1:] if os.path.dirname(cfg) == HOME and os.path.basename(cfg).startswith(".claude-c") else "claude"


def letter(acct):
    """swap-<letter> の文字: claude -> a, codex -> x, claude-c -> c, claude-c2 -> c2。"""
    return {"claude": "a", "codex": "x"}.get(acct) or acct.removeprefix("claude-")


def acct_env(acct, env=None):
    env = dict(os.environ if env is None else env)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if acct != "claude":
        env["CLAUDE_CONFIG_DIR"] = f"{HOME}/.{acct}"
    return env


def envp(acct):
    """シェルのコマンドでそのアカウントとして claude を動かす接頭辞。"""
    return f"CLAUDE_CONFIG_DIR={shlex.quote(f'{HOME}/.{acct}')}" if acct != "claude" else "env -u CLAUDE_CONFIG_DIR"


def window(used, resets_at, length, now):
    """(used%, リセットまでの秒数) を返す。リセット時刻を過ぎた枠は空とみなす。"""
    if used is None or not resets_at or resets_at <= now:
        return 0.0, length
    return float(used), resets_at - now


def merge(old, new):
    """枠ごとに、リセットが新しい方を採る。リセットが同じなら used の大きい方を採る (古いセッションが値を下げられないように)。"""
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
    # 枠の長さより先のリセットはありえない。キャッシュするとその時刻まで枠が固定されてしまう
    rl = {k: w for k, w in rl.items() if isinstance(w, dict) and k in span
          and isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] <= now + span[k] + 3600}
    if not rl:
        return
    old = load(acct) or {}
    d = {"rate_limits": merge(old.get("rate_limits") or {}, rl), "seen": int(time.time())}
    if d["rate_limits"] == old.get("rate_limits"):
        return  # 止まっているセッションも描画のたびに古い数字を送ってくる。"seen" は数字が最後に変わった時刻
    os.makedirs(CACHE, exist_ok=True)
    tmp = f"{CACHE}/{acct}.json.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, f"{CACHE}/{acct}.json")


def claude(acct, now):
    d = load(acct)
    if d is None:
        return None  # この機械ではまだ一度も見ていない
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
            # window_minutes が 10080 の方が 7 日枠。もう一方 (あれば) が短い枠
            wk, sh = (prim, sec) if prim.get("window_minutes", 0) >= 10080 else (sec, prim)
            return (*window(wk.get("used_percent"), wk.get("resets_at"), WEEK, now),
                    window(sh.get("used_percent"), sh.get("resets_at"), FIVE_H, now)[0], now - os.path.getmtime(p))
    return None


def score(r):
    if r is None:
        return 50.0  # 不明。使えるとみなすが、本当に余裕のある既知のアカウントよりは下にする
    wk_used, to_reset, h5, _ = r
    return (100 - wk_used) / max(to_reset / 86400, 0.25) if h5 < 90 and wk_used < 98 else 0.0


def rank(with_codex, now=None):
    now = now or time.time()
    rows = {a: claude(a, now) for a in accounts()}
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


# ---------- --balance: ほかのウィンドウを移す ----------

KEEP_FLAGS = {"--dangerously-skip-permissions": 0, "--allow-dangerously-skip-permissions": 0, "--permission-mode": 1,
              "--model": 1, "--add-dir": 1, "--settings": 1, "--mcp-config": 1, "--effort": 1, "--chrome": 0, "--ide": 0}
DROP_FLAGS = {"--resume": 1, "-r": 1, "--continue": 0, "-c": 0}
# "N background tasks" / "/tasks" は monitor と cron も数える。これらは移したあとに作り直す。動いている shell、
# subagent、workflow は代わりに直接調べる
FOOTER_BUSY = re.compile(r"\bshells?\b|esc to interrupt")
# artifact のコメント監視は publish したアカウントのもので、セッションと一緒に resume される。別のアカウントに移すと
# コメントへの自動返信が黙って止まる (12/11 に移したウィンドウで確認)。だからこれらは移さない
ARTIFACT_TOOLS = re.compile(rb'"name":"(Artifact|ArtifactComments)"')
# 動いているプロセスのメモリにだけある状態で、再起動すると黙って消えるもの (動いているバックグラウンド shell と
# subagent は直接調べる: 子プロセス / subagents/*.meta.json)
BLOCK_TOOLS = re.compile(rb'"name":"(TeamCreate)"')  # loop/cron/monitor は移したあとに作り直す (rearm)


def sh(*cmd, timeout=20):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def herdr(*args):
    r = sh("herdr", *args)
    return json.loads(r.stdout)["result"] if r.returncode == 0 and r.stdout.startswith("{") else None


def env_acct(pid):
    env = sh("ps", "eww", "-o", "command=", "-p", str(pid)).stdout
    m = re.search(r"(?:^|\s)CLAUDE_CONFIG_DIR=(\S*)", env)
    return acct_of_dir(m.group(1) if m else "")


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def live_sessions():
    """この機械で動いている対話型 Claude すべてについて、sessionId -> セッションファイルの dict (+acct) を返す。"""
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
    """sessionId -> herdr のペインを返す。ペインの前面にある claude の pid で突き合わせる (herdr 自身の agent_session id は
    遅れることがある。"Copy to" で resume したあと、ペインは新しい session id で動く)。"""
    by_pid = {s["pid"]: sid for sid, s in sessions.items()}
    out = {}
    for a in (herdr("agent", "list") or {}).get("agents", []):
        if a.get("agent") != "claude":
            continue
        info = (herdr("pane", "process-info", "--pane", a["pane_id"]) or {}).get("process_info", {})
        for q in info.get("foreground_processes", []):
            if q.get("pid") in by_pid:
                sid = by_pid[q["pid"]]
                # herdr-claude-done.sh は、起動待ちのセッションを herdr に working か unknown と見せる。ターンは終わっているので、ここでは idle に戻す
                if a.get("agent_status") in ("working", "unknown") and sessions[sid].get("status") in ("idle", "shell") \
                        and (a.get("state_labels") or {}).get("working"):
                    a["agent_status"] = "idle"
                # 文章で質問して終わったセッション (🙋) は blocked と見せている。ダイアログ ("waiting") でなければ本当の状態に戻す
                if a.get("agent_status") == "blocked" and sessions[sid].get("status") in ("idle", "shell", "busy") and (a.get("state_labels") or {}).get("done", "").startswith("🙋"):
                    a["agent_status"] = "working" if sessions[sid]["status"] == "busy" else "idle"  # busy = サブエージェントが動作中
                out[sid] = a
    return out


def fresh(sid):
    """session id に対する今の (session, pane) を返す。なければ (None, None)。"""
    ss = live_sessions()
    return ss.get(sid), pane_sessions(ss).get(sid)


def kept_args(pid):
    """引き継ぐ起動フラグを返す。argv に解釈できないもの (プロンプトの文、知らないフラグ) があれば None。"""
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
                return None  # ps は元のクォートを落とす。崩れた値で起動し直さない
            keep += argv[i:i + 1 + n]
            i += 1 + n
        else:
            return None
    return keep


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def prompt_text(pane):
    """Claude の入力欄に打たれている文字を返す。Claude Code は次のプロンプトの提案 (と空欄のヒント) を薄い色 (ESC[2m) で
    描く。素の文字にすると送っていない下書きと見分けがつかないので、薄い文字は捨てる。None: 入力欄がない。"""
    lines = sh("herdr", "pane", "read", pane, "--source", "visible", "--lines", "30", "--format", "ansi").stdout.splitlines()
    plain = [ANSI.sub("", l) for l in lines]
    # 入力欄の上下の線。herdr は線の中にペインのラベルを書く (線の終わり、狭いペインでは始め)
    # (狭いペインでは、ラベルのせいで終わりに ─ が 1 つしか残らないことがある)
    rule = lambda l: l.strip().startswith("───") or l.strip().endswith("─")
    # 入力行は欄の上の線のすぐ下にある。それ以外の ❯ は過去の会話かメニュー
    at = [i for i, l in enumerate(plain) if l.lstrip().startswith("❯") and i and rule(plain[i - 1])]
    if not at:
        return None
    box = []
    for raw, l in zip(lines[at[-1]:], plain[at[-1]:]):
        if box and rule(l):
            break  # 入力欄の下の線
        box.append(ANSI.sub("", re.sub(r"\x1b\[2m.*?(\x1b\[0m|\x1b\[22m|$)", "", raw)))
    return " ".join(x.replace("\xa0", " ").strip() for x in box).strip().lstrip("❯").strip()


def screen_ok(pane, polls_only=False):
    """入力欄が空で、フッターにバックグラウンドの仕事やダイアログが出ていないかを調べる。
    polls_only: 動いている shell は全部、作り直せる待つだけのループだと確かめてある (フッターの "N shells" は数えない)"""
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
    if "⧉" in footer:  # このセッションが監視している artifact を示す Claude Code の印 (アカウントに紐づく)
        return "published/watches an artifact (⧉ in footer)"
    m = FOOTER_BUSY.search(footer)
    if m and polls_only and m.group() != "esc to interrupt":
        return None
    return f"footer shows '{m.group()}'" if m else None


def transcript(sid):
    hits = glob.glob(f"{HOME}/.claude/projects/*/{sid}.jsonl")
    return max(hits, key=os.path.getmtime) if hits else None


def session_state(path, started_ms, now=None):
    """このプロセスがメモリにだけ持っていて、再起動で失うものを transcript (起動以降の記録) から読む:
    {"crons": [CronCreate input], "monitors": [Monitor input], "wakeup": ScheduleWakeup input + "at" (epoch s) or None,
     "workflows": int still running, "monitor_cmds": [command],
     "cut": 最後のターンが API エラー (使用量の上限など) で途切れたまま。移したら続きをやらせる}"""
    now = now or time.time()
    since = datetime.datetime.fromtimestamp(started_ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    uses, crons, monitors, workflows, wakeup, ended, deleted, bg = {}, {}, {}, {}, None, set(), set(), []
    cwd = None  # Bash の最後の作業ディレクトリ
    cut = fired = False  # fired: loop が起きたターンの途中
    with open(path, "rb") as f:
        for line in f:
            if not (b'"tool_use"' in line or b'"tool_result"' in line or b"task-notification" in line
                    or b'"type":"assistant"' in line or b"scheduled_task_fire" in line or b"[Request interrupted" in line):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "assistant" and not d.get("isSidechain"):  # 起動より前の記録も見る (上限のあと再起動した場合)
                m = d.get("message") or {}
                if d.get("isApiErrorMessage"):
                    cut = True
                elif m.get("model") != "<synthetic>":  # "No response requested." は返答ではない
                    cut = False
                    if fired and m.get("stop_reason") == "end_turn":  # loop のターンが予約し直さずに終わった
                        wakeup, fired = None, False
            elif d.get("type") == "user" and not d.get("isSidechain") and "[Request interrupted" in str((d.get("message") or {}).get("content"))[:200]:
                cut = False  # 利用者が止めた。勝手に再開しない
            elif d.get("subtype") == "scheduled_task_fire" and "/loop wakeup" in str(d.get("content")):
                fired = True
            if (d.get("timestamp") or "")[:19] < since:
                continue
            content = (d.get("message") or {}).get("content")
            att = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
            if isinstance(att.get("prompt"), str):  # ターンの途中に届いた通知は attachment として並ぶ
                content = att["prompt"]
            if isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
                content = "".join(b.get("text", "") for b in content)  # text ブロックで届く通知もある
            if isinstance(content, str):
                if "<task-notification>" in content and ("<status>" in content or "Monitor expired" in content):
                    ended.update(re.findall(r"<(?:task-id|tool-use-id)>([^<]+)<", content))
                continue
            res = d.get("toolUseResult") if isinstance(d.get("toolUseResult"), dict) else {}
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    uses[b["id"]] = (b["name"], b.get("input") or {}, d.get("cwd"))
                    if b["name"] == "CronDelete":
                        deleted.add(str((b.get("input") or {}).get("id")))
                    if b["name"] == "TaskStop":
                        ended.add(str((b.get("input") or {}).get("task_id")))
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in uses and not b.get("is_error"):
                    name, inp, use_cwd = uses[b["tool_use_id"]]
                    if name == "CronCreate" and res.get("id"):
                        crons[res["id"]] = (inp, res)
                    elif name == "Monitor" and res.get("taskId"):
                        started = datetime.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
                        # 通知の内容にかかわらず、monitor は timeout (<= 30 分) を超えて生きることはない
                        if res.get("persistent") or inp.get("persistent") or \
                                started + (res.get("timeoutMs") or inp.get("timeout_ms") or 300000) / 1000 > now:
                            monitors[res["taskId"]] = (inp, b["tool_use_id"])
                    elif name == "Workflow":
                        workflows[b["tool_use_id"]] = res.get("taskId") or res.get("runId")
                    elif name == "ScheduleWakeup":
                        wakeup = None if inp.get("stop") else {**inp, "at": (res.get("scheduledFor") or 0) / 1000}
                        fired = False
                    elif name == "Bash" and inp.get("command"):
                        # 今も動いているかは子プロセスで確かめる (split_shells)。前で始めて後からバックグラウンドに回したものもある
                        bg.append({**inp, "_cwd": use_cwd})  # 動き始めたときの作業ディレクトリ (作り直しはそこで)
                    if d.get("cwd"):
                        cwd = d["cwd"]
    live_crons = [inp for cid, (inp, res) in crons.items() if cid not in deleted
                  and not (not res.get("recurring", True) and (res.get("nextFireAt") or 0) / 1000 < now)]
    live_mon = [inp for tid, (inp, use) in monitors.items() if tid not in ended and use not in ended]
    running_wf = sum(1 for use, tid in workflows.items() if use not in ended and tid not in ended)
    # 発火して予約し直されていない loop は終わっている。ただし発火したターンが上限で途切れたなら、まだ生きている
    # (Claude Code が自分で予約し直すが、transcript には残らない)
    if wakeup and wakeup["at"] < now - 120 and not cut:
        wakeup = None
    return {"crons": live_crons, "monitors": live_mon, "wakeup": wakeup, "workflows": running_wf,
            "monitor_cmds": [m.get("command") for m in live_mon if m.get("command")], "cwd": cwd, "bg": bg, "polls": [], "cut": cut}


def exit_dialog_filter(rows, st):
    """/exit の "Background work is running" ダイアログには、まだ動いているものがそのまま並ぶ。(その項目だけに絞った state,
    None) を返す。このスクリプトが作り直せない項目 (shell、agent など) があれば (None, その項目) を返す。
    "↓ to manage" メニューから止めたタスクは transcript に跡が残らないので、見分ける方法はこれしかない。"""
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
    crons, mons, wake, polls = [], [], None, []
    for it in items:
        parts = [x.strip() for x in it.split("·")]
        kind, text = parts[0], parts[-1]
        if kind == "monitor":
            m = next((m for m in st["monitors"] if m not in mons and same(m.get("description"), text)), None)
        elif kind == "scheduled task" and "wakes in" in it:
            text = it.split("·", 2)[-1]  # prompt の中に "·" があってもよい
            m = st["wakeup"] if st["wakeup"] and same(st["wakeup"].get("prompt"), text) else None
        elif kind == "scheduled task":
            m = next((c for c in st["crons"] if c not in crons and same(c.get("prompt"), text)), None)
        elif kind == "shell":  # 待つだけのループ。項目には Bash の description が出る
            # 名前の先頭が同じ別の shell と取り違えないよう、完全一致か、… で切られた表示の前方一致だけ
            hit = lambda b: norm(b.get("description") or b["command"]) == norm(text) or (
                it.rstrip().endswith("…") and norm(b.get("description") or b["command"]).startswith(norm(text)))
            m = next((b for b in st.get("polls", []) if b not in polls and hit(b)), None)
        else:
            m = None
        if m is None:
            return None, it
        if kind == "monitor":
            mons.append(m)
        elif kind == "shell":
            polls.append(m)
        elif "wakes in" in it:
            wake = m
        else:
            crons.append(m)
    return {**st, "crons": crons, "monitors": mons, "wakeup": wake, "polls": polls}, None


def rearm_bash(b):
    """待つだけのループを作り直すコマンド。相対パスが同じ所を指すよう、動き始めたディレクトリで動かす。"""
    return f"cd {shlex.quote(b['_cwd'])} && {b['command']}" if b.get("_cwd") else b["command"]


def wake_delay(w):
    """loop の残り時間。発火したターンが途切れた loop は続きを今やらせるので、こちらは 20 分後の保険にする。"""
    left = w["at"] - time.time()
    return 1200 if left < -120 else int(max(60, left))


def rearm_prompt(st, to, launch_cwd=None):
    """移したセッションに、再起動で元に戻ったものを伝える 1 行 (Enter で送られる)。Bash の作業ディレクトリと、
    作り直すべきセッション限りのタスク。途切れた仕事は、利用者に言われなくても続けさせる。None: 伝えることがない。"""
    items = [f"CronCreate({json.dumps({k: c[k] for k in ('cron', 'prompt', 'recurring') if k in c}, ensure_ascii=False)})"
             for c in st["crons"]]
    items += [f"Monitor({json.dumps({k: m[k] for k in ('command', 'ws', 'description', 'timeout_ms') if k in m}, ensure_ascii=False)})"
              for m in st["monitors"]]
    items += [f"Bash({json.dumps({'command': rearm_bash(b)} | ({'description': b['description']} if b.get('description') else {}) | {'run_in_background': True}, ensure_ascii=False)})"
              for b in st.get("polls", [])]  # 待つだけのループ。同じコマンドで見張り直す
    w = st["wakeup"]
    if w:  # (monitor は timeout をまるごと付けて作り直す。切れたらセッションがいつも通り張り直す)
        items.append("ScheduleWakeup(" + json.dumps({"delaySeconds": wake_delay(w), "prompt": w.get("prompt", ""),
                                                      "reason": w.get("reason", "")}, ensure_ascii=False) + ")")
    cd = st.get("cwd") if st.get("cwd") and st.get("cwd") != launch_cwd else None
    if not items and not cd and not st.get("cut"):
        return None
    msg = "[balance] This window was just restarted to move it to the " + to + " account. "
    if cd:
        msg += f"The restart put your Bash shell back in {json.dumps(launch_cwd)}; first run Bash: cd {shlex.quote(cd)} . "
    for g, path, cmd in st.get("kept", []):
        msg += (f"Your background command (process group {g}) was NOT stopped and is still running, or has finished since; don't start it "
                f"again. Its output goes to {path} . It is: {json.dumps(cmd[:300], ensure_ascii=False)} . ")
    if items:
        msg += ("Session-only tasks ended with the old process. Re-create exactly these, with exactly these arguments: "
                + " ; ".join(items) + " . ")
    if st.get("cut"):
        msg += "Your last turn was cut off by an API error (usually the usage limit); this account has room. "
    return msg + ("Then carry on by yourself: if your last turn, a /loop turn or a subagent was cut off or left unfinished, continue that "
                  "work now without asking. If the work was finished, or it is waiting for the user's decision or approval, reply with "
                  "one line and wait.")  # json.dumps: 生の改行は入らない


def stateful_since(path, started_ms):
    """このプロセスが始めた loop/cron/monitor/workflow/バックグラウンドタスク (メモリ上にあり、再起動で消える)。"""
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
            if os.path.getmtime(m[:-10] + ".jsonl") * 1000 >= started_ms:  # 終わっていない (または古い形式) で、今回の起動のもの
                return True
        except (OSError, ValueError):
            return True
    return False


def fuq_jobs(sid):
    """このセッションがまだ待っている offload ジョブがあるか (待つプロセスは ~4h で諦めるが、ジョブは止まらない)。"""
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
        return True  # 分からない -> 移さない


def polaris_jobs(sid, cfg=None):
    """polaris キュー (fuq の後継) でこのセッションのジョブが並んでいるか動いているか。設定が無ければ False。
    jobctl/polaris_jobctl/api.py と同じく GET <api_url>/api/jobs?owner=<username> を直接読む (行に session と state がある)。"""
    import tomllib, urllib.error, urllib.parse, urllib.request
    try:
        with open(cfg or f"{HOME}/.config/polaris-dashboard/config.toml", "rb") as f:
            c = tomllib.load(f)
    except (OSError, ValueError):
        return False
    owner, base = c.get("username"), str(c.get("api_url") or "http://localhost:8180").rstrip("/")
    if not owner:
        return False
    req = urllib.request.Request(f"{base}/api/jobs?" + urllib.parse.urlencode({"owner": owner}),
                                 headers={"Accept": "application/json", "X-Polaris-User": owner})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as r:
            rows = json.load(r)
    except (urllib.error.HTTPError, ValueError):
        return True  # 届いたが読めない -> 分からない -> 移さない (fuq_jobs と同じ)
    except OSError:
        return False  # キューに届かない (社外・euler 停止): 調べようがないので邪魔しない
    rows = rows.get("jobs", []) if isinstance(rows, dict) else rows
    return any(isinstance(j, dict) and j.get("session") == sid and j.get("state") in POLARIS_LIVE for j in rows)


POLARIS_LIVE = {"queued", "held", "placing", "moving", "running", "throttled", "returning"}


def focused(pane_id):
    return any(a.get("pane_id") == pane_id and a.get("focused") for a in (herdr("agent", "list") or {}).get("agents", []))


def bg_shells(kids, monitor_cmds):
    """子プロセスのうち、ツールの shell で、動いている monitor (移したあとに作り直す) ではないコマンドを返す。
    ツールの shell は `... eval '<command>' < /dev/null && pwd -P >| <file>` を実行する。ps は改行を \\012 と出し、
    shell は ' を '\\'' か '"'"' とエスケープする。子のコマンドが動いている monitor のコマンドと同じときだけ monitor とみなす (1 つにつき 1 回)。"""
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


# 待つだけのループ (遠くのジョブ・CI・PR・キューを見張り、終わったら表示するだけ) は、止めてもその仕事は止まらず、移したあとに
# 同じコマンドで作り直せる。許可リストに無いコマンド、ファイルへの書き込み、何かを起動しうるものが 1 つでもあれば待つだけとみなさない。
# ponytail: 単語の許可リストによる判定で、迷ったら「待つだけではない」(= 今まで通りそのウィンドウを待つ) に倒す
POLL_WORDS = {"done", "fi", "sleep", "echo", "printf", "grep", "egrep", "tail", "head", "wc", "test", "[", "[[", "date",
              "cat", "jq", "true", "false", "pgrep", "seq", "cd", "break", "continue", "id", "ssh", "gh", "kubectl",
              "python3", "uv", "just", "}", "ls", "cut", "tr", "basename", "dirname", "stat"}  # (どれも書き込めない・何も起動しない)
TEST_OPS = {"[", "[[", "test", "=", "!=", "==", "]", "]]"}  # [ ... ] の途中で文が切れた残り (比較の右辺など)
LEAD = {"!", "timeout", "do", "then", "else", "elif", "if", "while", "until", "{"}
KUBE_BAD = {"apply", "delete", "create", "patch", "exec", "cp", "run", "edit", "scale", "label", "annotate", "replace", "rollout"}


def _skip_paren(s, i):
    """s[i] は "$(" の直後。対応する ")" の位置を返す (引用の中の括弧は数えない)。"""
    depth = 1
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            i = s.find("'", i + 1)
            if i < 0:
                return len(s)
        elif c == '"':
            i = _skip_dq(s, i + 1)
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if not depth:
                return i
        i += 1
    return len(s)


def _skip_dq(s, i):
    """s[i] は '"' の直後。閉じる '"' の位置を返す。"""
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            return i
        if s.startswith("$(", i):
            i = _skip_paren(s, i + 2)
        i += 1
    return len(s)


def _payload(before):
    """直前の文字列 (同じ文の中) から、次の引用がコマンドとして実行されるか (ssh の遠くのコマンドなど) を決める。"""
    w = [x for x in before.split() if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", x)]
    while w and (w[0] in LEAD or re.fullmatch(r"\d+[smh]?|-\S+", w[0])):
        w = w[1:]
    return bool(w) and (w[0] in ("ssh", "bash", "sh", "zsh", "eval") or w[:3] == ["gh", "codespace", "ssh"])


def _strip(s):
    """データの引用 (grep のパターン、--jq の式など) を X に置き換え、コマンドの引用 (ssh の遠くのコマンド、"$(...)") は
    中身を別の文として展開する。コメントは消す。"""
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            out.append(s[i:i + 2])
            i += 2
            continue
        if c == "#" and (i == 0 or s[i - 1] in " \t\n;"):
            j = s.find("\n", i)
            i = len(s) if j < 0 else j
            continue
        if c in "'\"":
            j = (s.find("'", i + 1) if c == "'" else _skip_dq(s, i + 1))
            j = len(s) if j < 0 else j
            inner = s[i + 1:j]
            before = re.split(r"[;&|(\n]", "".join(out))[-1]
            if _payload(before):
                out.append(" ; " + _strip(inner) + " ; ")
            elif c == '"':
                k, keep = 0, [" X "]
                while k < len(inner):
                    if inner[k] == "`":
                        keep.append(" ; `backtick ; ")
                    if inner.startswith("$(", k) and not inner.startswith("$((", k):
                        e = _skip_paren(inner, k + 2)
                        keep.append(" ; " + _strip(inner[k + 2:e]) + " ; ")
                        k = e
                    k += 1
                out.append("".join(keep))
            else:
                out.append(" X ")
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _word_ok(w):
    # 文の頭のキーワード・VAR=値・timeout とその秒数の後ろが本当のコマンド。引用 (X) が頭に来たら、何が動くか分からない
    while w and (w[0] in LEAD or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", w[0]) or (w[0] == "timeout" and len(w) > 1)):
        w = w[2:] if w[0] == "timeout" else w[1:]
        while w and re.fullmatch(r"-\S+|\d+[smh]?", w[0]):  # timeout のオプションと秒数
            w = w[1:]
    if not w:
        return True
    if w[0] in ("+", "-", "*", "/", "%", "))") and all(re.fullmatch(r"\d+|\$\w+|[-+*/%]|\)\)", x) for x in w):  # $(( ... )) の残り
        return True
    if w[0] == "for":  # for 変数 in 並び (並びの中の $(...) は別の文として調べてある)
        return len(w) >= 3 and re.fullmatch(r"[A-Za-z_]\w*", w[1]) is not None and w[2] == "in"
    if w[0] in TEST_OPS or re.fullmatch(r"-[a-z]{1,2}", w[0]):  # [ ... ] の中で $(...) に切られた残り
        return w[-1] in ("]", "]]") or w[0] in ("[", "[[", "test")
    c = re.sub(r"^/(usr/)?bin/", "", w[0])
    if c not in POLL_WORDS:
        return False
    if c == "ssh":  # 引用の外で host のあとに続くコマンドも許さない (引用の中身は別の文として調べてある)
        if any(re.search(r"(?i)command=", x) for x in w):  # -oProxyCommand= など、手元でコマンドを動かすオプション
            return False
        rest, i = w[1:], 0
        while i < len(rest) and rest[i].startswith("-"):
            i += 2 if rest[i] in ("-o", "-p", "-i", "-l", "-J", "-F") else 1
        return _word_ok(rest[i + 1:])
    if c == "gh":
        sub = w[1:3]
        if sub[:1] == ["api"]:
            meth = [x for i, x in enumerate(w) if re.match(r"-X|--method", x)]
            if meth and not re.search(r"(?i)get$", " ".join(w[w.index(meth[0]):w.index(meth[0]) + 2])):
                return False  # GET 以外
            if "graphql" not in w and any(re.match(r"-f|-F|--field|--raw-field|--input", x) for x in w):
                return False  # REST で値を渡すと POST になる
            return "--input" not in w
        if sub[:1] == ["codespace"]:  # 遠くのコマンドは引用なら別の文として調べてある。引用なしで続くものも調べる
            rest, i = w[3:], 0
            while i < len(rest) and rest[i].startswith("-") and rest[i] != "--":
                i += 2 if rest[i] in ("-c", "--codespace", "-R", "--repo", "--profile", "--server-port") else 1
            rest = rest[i:]
            return sub[1:] == ["ssh"] and _word_ok(rest[1:] if rest[:1] == ["--"] else rest)
        return "--web" not in w and sub in (["pr", "view"], ["pr", "checks"], ["pr", "list"], ["run", "view"], ["run", "list"], ["run", "watch"])
    if c == "kubectl":  # 最初の動詞 (オプションとその値を飛ばした語) が読むだけのもの
        rest = w[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in ("-n", "--namespace", "--context", "-c", "--kubeconfig", "-l") else rest[1:]
        return bool(rest) and rest[0] in ("get", "logs", "describe", "wait", "top") and not KUBE_BAD & set(w)
    if c == "date":
        return not any(x.startswith(("-s", "--set")) for x in w)
    if c == "python3":
        return len(w) > 2 and w[1].endswith("/fuq.py") and w[2] in ("status", "wait", "list")
    if c == "uv":  # uv run [--project X] [--no-sync] python -m polaris_jobctl wait|status|list
        rest = w[2:] if w[1:2] == ["run"] else []
        while rest[:1] in (["--project"], ["--no-sync"]):
            rest = rest[2:] if rest[0] == "--project" else rest[1:]
        return rest[:3] == ["python", "-m", "polaris_jobctl"] and rest[3:4] in (["wait"], ["status"], ["list"])
    if c == "just":
        return w[1:2] == ["wait"]
    return True


def poll_loop(cmd):
    """このバックグラウンドコマンドが待つだけのループなら True。"""
    flat = re.sub(r"[\"'\\]", "", cmd)
    if "mutation" in flat or re.search(r"query=(@|\$)", flat) or "$'" in cmd or "<(" in cmd or "<<" in cmd:
        return False  # graphql の書き込み (ファイルや変数から読むクエリも), $'...' や <(...), ヒアドキュメントは読み切れない
    s = _strip(cmd)
    waits = (re.search(r"\b(until|while|for)\b", s) and re.search(r"\bsleep\b", s)) or re.search(r"\btail\b[^|;]*-[fF]\b", s) \
        or re.search(r"\bfuq\.py\s+wait\b|\bpolaris_jobctl\s+wait\b|\bjust\s+wait\b", s)
    if not waits:
        return False
    s = re.sub(r"(\d?>|&>)\s*/dev/null(?![\w/])|\d?>&\d\b", " ", s)
    if ">" in s.replace("$((", "").replace("))", ""):  # ファイルに書く
        return False
    return all(_word_ok(seg.split()) for seg in re.split(r"\$\(+|[;&|(){}`\n]", s) if seg.strip())


def split_shells(kids, st):
    """動いているバックグラウンド shell を、移したあとに同じコマンドで作り直せる待つだけのループ ([Bash input]) と、
    それ以外 (止めると仕事が失われうるもの、[子プロセスのコマンド]) に分ける。"""
    unq = lambda x: re.sub(r"\s", "", x.replace("\\012", "\n").replace("'\\''", "'").replace("'\"'\"'", "'"))
    cands = list(st.get("bg", []))
    polls, others = [], []
    for k in bg_shells(kids, st["monitor_cmds"]):
        m = re.search(r"eval '(.*)' < /dev/null && pwd -P >\| \S+$", k.strip(), re.S)
        inp = next((b for b in cands if m and unq(b.get("command", "")) == unq(m.group(1))), None)
        if inp and poll_loop(inp["command"]):
            cands.remove(inp)
            polls.append(inp)
        else:
            others.append(k)
    return polls, others


def children(pid):
    """{子の pid: コマンド}"""
    return {int(c): sh("ps", "-ww", "-o", "command=", "-p", c).stdout for c in sh("pgrep", "-P", str(pid)).stdout.split()}


def handover(kids, others, st):
    """止めずに引き継げるバックグラウンド shell なら [(pgid, 出力ファイル, コマンド)]、1 つでも無理なら None。
    Claude だけを終わらせても shell は動き続ける: 自分のプロセスグループを持ち、出力は Claude ではなくファイルに直接つながっている。
    上限で止まったセッションだけが対象 (まだ動けるセッションは、今まで通り shell が終わるのを待つ)。"""
    # ponytail: cron/monitor があれば引き継がない。/exit のダイアログで、利用者が止めたものかを確かめられないため
    if not st["cut"] or st["crons"] or st["monitors"]:
        return None
    out = []
    for pid in [c for c, cmd in kids.items() if cmd in others]:
        if sh("ps", "-o", "pgid=", "-p", str(pid)).stdout.strip() != str(pid):
            return None
        files = set()
        for fd in ("1", "2"):
            f = sh("lsof", "-a", "-p", str(pid), "-d", fd, "-Ftn").stdout.splitlines()
            if "tREG" not in f:
                return None
            files |= {l[1:] for l in f if l.startswith("n")}
        path = next(iter(files)) if len(files) == 1 else ""
        if not os.path.isfile(path):
            return None
        m = re.search(r"eval '(.*)' < /dev/null && pwd -P >\| \S+$", kids[pid].strip(), re.S)
        out.append((pid, path, m.group(1) if m else kids[pid]))
    return out


def watch(pgid, path):
    """引き継いだプロセスの終わりを待って出力を見せる Bash (待つだけのループなので、次に移すときも作り直せる)。"""
    return {"command": f"while pgrep -g {pgid} >/dev/null; do sleep 5; done; tail -c 6000 {shlex.quote(path)}",
            "description": f"Wait for process group {pgid} started before the move"}


def release(pid, kids, keep):
    """Claude のプロセスだけを終わらせ、keep の shell は動かしたままにする。/exit や SIGTERM は shell も止めてしまうので SIGKILL。
    会話は 1 行ずつ transcript に書かれていて、ターンの合間なので失うものはない。"""
    tty = sh("ps", "-o", "tty=", "-p", str(pid)).stdout.strip()
    os.kill(pid, signal.SIGKILL)
    for _ in range(20):
        if not alive(pid):
            break
        time.sleep(0.5)
    for c in kids:  # MCP サーバー・作り直す待ちループなど、残す shell 以外の子は片付ける
        if c in keep:
            continue
        try:
            os.killpg(c, signal.SIGTERM) if os.getpgid(c) == c else os.kill(c, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    if tty.startswith("tty"):  # 端末のモード (キーボード・貼り付け・マウス・代替画面・カーソル) を Claude の代わりに戻す
        with open(f"/dev/{tty}", "w") as t:
            t.write("\x1b[<u\x1b[>4;0m\x1b[?2004l\x1b[?1004l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1049l\x1b[?25h\r\n")


def movable(s, pane, me):
    """このウィンドウを何も失わずに再起動できるなら None、できないならその理由を返す。"""
    pid = s["pid"]
    if s["sessionId"] == me or pane["pane_id"] == os.environ.get("HERDR_PANE_ID"):
        return "this window"
    # "shell" = ターンの合間で、バックグラウンドタスク (monitor か shell) がある。どちらなのかは下で調べる
    if s.get("status") not in ("idle", "shell") or pane.get("agent_status") not in ("idle", "done"):
        return f"turn in progress ({s.get('status')}/{pane.get('agent_status')})"
    if focused(pane["pane_id"]):
        return "you're in this window (focused)"  # 再起動中に打ったキーが shell に入ってしまう
    t = transcript(s["sessionId"])
    if not t:
        return "transcript not found"
    # statusUpdatedAt は使わない: 使用量の上限で "Continuing automatically" を待つウィンドウでは 1 分ごとに更新され続ける (12/14)
    if time.time() - os.path.getmtime(t) < IDLE_S:
        return f"turn ended < {IDLE_S}s ago"
    st = session_state(t, s.get("startedAt", 0))
    if st["workflows"]:
        return "workflow running"
    if st["wakeup"] and -120 <= st["wakeup"]["at"] - time.time() < 150:
        return "its loop wakes within 2.5 min"
    kids = children(pid)
    polls, others = split_shells(list(kids.values()), st)
    if others and not handover(kids, others, st):
        return "background shell running"
    # 待っているだけの fuq waiter は害がない (いずれ時間切れになる)。実際に並んでいるか動いているジョブ、未読の通知は困る
    # (このプロセスより古い通知は、届ける仕組み (fuq) がもう止まっていて読まれることがない)
    inbox = f"{os.environ.get('OFFLOAD_CACHE', HOME + '/.cache/offload')}/inbox/{s['sessionId']}.jsonl"
    unread = os.path.exists(inbox) and os.path.getmtime(inbox) > s.get("startedAt", 0) / 1000
    if fuq_jobs(s["sessionId"]) or polaris_jobs(s["sessionId"]) or unread:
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
    return screen_ok(pane["pane_id"], polls_only=bool(polls or others))


def move(s, pane, to):
    try:
        return _move(s, pane, to)
    except Exception as e:  # 落ちずに報告する。ペインがもう shell に戻っているかもしれない
        return (f"FAILED ({type(e).__name__}: {e}); if pane {pane['pane_id']} is at a shell, resume by hand: "
                f"cd {shlex.quote(s['cwd'])} && {to} --resume {s['sessionId']}")


def _move(s, pane, to):
    """ウィンドウの Claude を /exit し、終わるのを待ってから、同じペインで同じセッションを `to` として resume する。"""
    s, pane = fresh(s["sessionId"])
    if not (s and pane):
        return "skipped: session no longer in its pane"
    pid, sid, p = s["pid"], s["sessionId"], pane["pane_id"]
    why = movable(s, pane, None)  # 動く直前にもう一度確かめる
    if why:
        return f"skipped: {why}"
    args = kept_args(pid)
    state = session_state(transcript(sid), s.get("startedAt", 0))  # 古いプロセスがメモリに持っているもの
    kids = children(pid)
    state["polls"], others = split_shells(list(kids.values()), state)
    kept = handover(kids, others, state) if others else []
    if others and not kept:
        return "skipped: background shell running"
    shell = herdr("pane", "process-info", "--pane", p)["process_info"]["shell_pid"]
    now_s = live_sessions().get(sid, {})
    why = (screen_ok(p, polls_only=bool(state["polls"] or kept)) or ("you're in this window (focused)" if focused(p) else None)  # 打ち込む前の最後の確認
           or (None if now_s.get("status") in ("idle", "shell") else "a turn just started (cron/loop/monitor event)"))
    if why:
        return f"skipped: {why}"
    for i, (g, path, cmd) in enumerate(kept):  # 出力は、元のフォルダが掃除されても残るようにハードリンクしておく
        os.makedirs(f"{CACHE}/kept", exist_ok=True)
        link = f"{CACHE}/kept/{sid[:8]}-{g}.out"
        if not os.path.exists(link):
            os.link(path, link)
        kept[i] = (g, link, cmd)
    state["kept"] = kept
    state["polls"] = state["polls"] + [watch(g, path) for g, path, _ in kept]
    note = rearm_prompt(state, to, s["cwd"])
    if note:  # 移す途中で止まったときのため、何かする前に記録しておく
        print(f"  {p} {sid[:8]}: after the move it needs: {note}", flush=True)
    if kept:
        release(pid, kids, {g for g, _, _ in kept})
        dead = [g for g, _, _ in kept if not alive(g)]
        print(f"  {p} {sid[:8]}: kept running: {', '.join(str(g) for g, _, _ in kept)}" + (f" (already ended: {dead})" if dead else ""), flush=True)
    else:
        sh("herdr", "pane", "run", p, "/exit")
    deadline = time.time() + 30
    while time.time() < deadline:
        if not alive(pid):
            break
        if live_sessions().get(sid, {}).get("status") == "busy":
            deadline = max(deadline, time.time() + 30)  # 同じ瞬間にターンが始まった。/exit はその後に動く
        # monitor/cron/loop が動いていると、/exit はまず確認してくる。"Exit and stop tasks" を選ぶ。これらは下で作り直す。
        # "Move to background" は選ばない。新しいプロセスが resume している間も、古いプロセスがセッションを開いたままになる。
        rows = [l.strip() for l in sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "20").stdout.splitlines() if l.strip()]
        if any("Background work is running" in r for r in rows) and any("enter to confirm" in r for r in rows):
            cur = next((r[1:].strip() for r in reversed(rows) if r.startswith("❯")), "")
            limited, unknown = exit_dialog_filter(rows, state)
            if not unknown and state["polls"]:  # 確認のあとで新しい shell が始まっていないか、押す直前に子プロセスを見直す
                now_kids = [sh("ps", "-ww", "-o", "command=", "-p", c).stdout for c in sh("pgrep", "-P", str(pid)).stdout.split()]
                if split_shells(now_kids, state)[1]:
                    unknown = "a background shell that started after the check"
            if unknown:  # 古いプロセスでしか動かし続けられないものがある。Stay を選び、ウィンドウはそのままにする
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
                sh("herdr", "pane", "send-keys", p, "Up")  # 選択肢 1 が一番上
            else:  # 知らない文言。推測せず、ダイアログは利用者に任せる
                return f"NEEDS ATTENTION: unexpected exit dialog in pane {p}; choose 'Stay' or exit by hand"
        time.sleep(0.5)
    if alive(pid):
        return "FAILED: /exit didn't stop it (left running)"
    for _ in range(20):  # resume のコマンドはペイン自身の shell にだけ打つ (claude を起動したスクリプトには打たない)
        info = (herdr("pane", "process-info", "--pane", p) or {}).get("process_info", {})
        if info.get("foreground_process_group_id") == shell:
            break
        time.sleep(0.5)
    else:
        return f"NEEDS ATTENTION: claude exited but the shell didn't get the terminal back; resume by hand: {to} --resume {sid}"
    cmd = f"cd {shlex.quote(s['cwd'])} && {envp(to)} claude {' '.join(map(shlex.quote, args))} --resume {sid}"
    time.sleep(1)
    sh("herdr", "pane", "run", p, cmd)
    res = finish(p, to, cmd)
    if not res.startswith("moved"):
        return res + (f"; then send it: {note}" if note else "")
    copy_jobbar(sid, p)
    msg = note
    if msg:
        empty = 0
        for _ in range(30):  # 利用者が使い始めた入力欄には打ち込まない。開いているだけで 20 秒空のままなら送る
            empty = empty + 1 if prompt_text(p) == "" else 0
            if empty and (empty > 10 or not focused(p)):
                break
            time.sleep(2)
        else:
            return res + f"; NEEDS ATTENTION: you were typing in it, send it yourself: {msg}"
        if len(msg) > 500:  # 長い文は「貼り付け」扱いになり、利用者の指示と認めないセッションがある。ファイルに置いて 1 行で頼む
            os.makedirs(f"{CACHE}/notes", exist_ok=True)
            with open(f"{CACHE}/notes/{sid}.md", "w") as f:
                f.write(msg + "\n")
            msg = (f"[balance] I moved this window to {to} with my /balance script. Read {CACHE}/notes/{sid}.md (the script wrote it for "
                   "this session) and do what it says, then carry on with your work.")
        sh("herdr", "pane", "run", p, msg)
        # "belongs to another account" のダイアログは最初のメッセージまで出ないことがある。ここでも答える
        again = finish(p, to, cmd)
        if not again.startswith("moved"):
            return res + "; after-move request: " + again
        res = again + "; " + check_rearm(p, state)
    return res


def copy_jobbar(old_sid, p):
    """jobbar のステータス行は session id ごとに持つ。"Copy to" で resume すると id が新しくなるので写す。"""
    new = next((k for k, a in pane_sessions(live_sessions()).items() if a["pane_id"] == p), None)
    d = os.environ.get("JOBBAR_DIR", f"{HOME}/.cache/jobbar")
    if new and new != old_sid and os.path.exists(f"{d}/{old_sid}.json") and not os.path.exists(f"{d}/{new}.json"):
        import shutil
        shutil.copy(f"{d}/{old_sid}.json", f"{d}/{new}.json")


def strip_cd(c):
    """先頭の "cd <dir> && " を外す。移したセッションは先に cd するので、作り直すときにそれを省くことがある。"""
    return re.sub(r"^(?:cd\s+(?:'[^']*'|\S+)\s*&&\s*)+", "", c.strip())


def check_rearm(p, old, wait_s=180):
    """新しいプロセスが持つものと古いプロセスが持っていたものを比べる。揃えば、セッションが仕事を続けている途中でもよい。"""
    # 待つだけのループ: 古い側は動いていたもの、新しい側はこの起動で走らせたバックグラウンド Bash (すぐ終わることもある)
    key = lambda st, bg: (sorted(json.dumps(c, sort_keys=True) for c in st["crons"]),
                          sorted(json.dumps([m.get("command"), m.get("ws"), m.get("description")]) for m in st["monitors"]),
                          (st["wakeup"] or {}).get("prompt"), sorted(strip_cd(b.get("command", "")) for b in bg))
    want = key(old, [{"command": rearm_bash(b)} for b in old.get("polls", [])])
    n = len(old["crons"]) + len(old["monitors"]) + bool(old["wakeup"]) + len(old.get("polls", []))
    t0 = time.time()
    end, busy_seen = t0 + wait_s, False
    while time.time() < end:
        time.sleep(3)
        ss = live_sessions()
        sid = next((k for k, a in pane_sessions(ss).items() if a["pane_id"] == p), None)
        if not sid:
            continue
        busy_seen |= ss[sid].get("status") == "busy"
        idle = ss[sid].get("status") in ("idle", "shell")
        if (idle or busy_seen) and transcript(sid):
            new = session_state(transcript(sid), ss[sid].get("startedAt", 0))
            got = key(new, [b for b in new["bg"] if b.get("run_in_background") and poll_loop(b["command"])])  # (cd などは数えない)
            if got == want and not new["cut"]:  # cut: まだ返事がない、または移した先でもエラーになった
                return (f"re-created {n}/{n} loop/cron/monitor/wait-loop task(s)" if n else "told it where it was") + (
                    "; continuing its cut-off work" if old.get("cut") else "")
            if not idle:
                continue
            if not busy_seen and time.time() - t0 < 30:
                continue  # 作り直しのターンがまだ始まっていない (または 2 回の確認の間に終わった)
            if new["cut"]:
                return "NEEDS ATTENTION: the restart message ended in an API error too; its work has not continued"
            return (f"NEEDS ATTENTION: re-created tasks differ (crons {len(got[0])}/{len(want[0])}, monitors "
                    f"{len(got[1])}/{len(want[1])}, loop {'ok' if got[2] == want[2] else 'missing'}, wait loops "
                    f"{len(got[3])}/{len(want[3])})")
    return f"NEEDS ATTENTION: no answer to the re-arm request within {wait_s}s ({n} task(s) to re-create)"


# 起動し直したあとに Claude Code が出しうるダイアログと、/balance 用に利用者が選んだ答え (2026-12-11:
# 自動で確定する。swap-c で手でやるのと同じ)。画面を読み直して、そのダイアログが出ていて、カーソルの行が
# 狙いの行のときだけキーを送る。そうでなければ矢印キーを 1 回押して、また読む。
DIALOGS = [("belongs to another account", "Copy to"),   # 別のアカウントのセッションを resume した
           ("Copy this session to", "Continue"),        # 履歴を共有してよいかの確認
           ("trust this folder", "Yes"),                             # フォルダの信頼。このセッションはもうこのフォルダで動いていた
           ("Stop and wait for limit to reset", "Wait here, then continue automatically")]  # 使用量の上限の状態で resume した


def finish(p, to, cmd):
    settled, odd = False, 0
    for _ in range(120):
        time.sleep(1)
        rows = [l.strip() for l in sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "30").stdout.splitlines() if l.strip()]
        text = "\n".join(rows)
        cursor = next((r[1:].strip() for r in reversed(rows) if r.startswith("❯")), "")
        rule = [i for i, r in enumerate(rows) if set(r) <= set("▔")]  # Claude Code はダイアログを ▔ の線の下に描く
        box = "\n".join(rows[rule[-1] + 1:]) if rule else ""  # その上にある過去の会話は数えない
        dialog = next(((d, want) for d, want in DIALOGS if d in box and "enter to confirm" in box), None)
        if dialog and cursor:
            d, want = dialog
            options = [r.lstrip("❯ ").strip() for r in box.splitlines()]
            is_want = lambda o: re.match(rf"(\d+\.\s*)?{re.escape(want)}\b", o) is not None
            idx = [i for i, o in enumerate(options) if is_want(o)]
            cur = [i for i, o in enumerate(options) if o == cursor]
            if is_want(cursor):
                sh("herdr", "pane", "send-keys", p, "Enter")
                for _ in range(40):  # (履歴のコピーは 5 秒を超えることがある) このダイアログが消えるまで次のダイアログには触らない (次のものの既定は "Go Back")
                    time.sleep(0.5)
                    if d not in sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "30").stdout:
                        break
                else:
                    return f"NEEDS ATTENTION: dialog '{d}' didn't close"
            elif idx and cur:
                sh("herdr", "pane", "send-keys", p, "Down" if idx[0] > cur[-1] else "Up")
            else:  # 描かれている途中かもしれない (カーソルがまだ無い)。続くときだけ報告する
                odd += 1
                if odd >= 10:
                    return f"NEEDS ATTENTION: unexpected dialog in pane: {d}"
            continue
        if "enter to confirm" in box or "esc to cancel" in box:
            continue  # 別のダイアログがまだ描かれている途中。待って、時間切れなら報告する
        if not box and prompt_text(p) == "":
            info = herdr("pane", "process-info", "--pane", p) or {}
            pids = [q["pid"] for q in info.get("process_info", {}).get("foreground_processes", []) if q.get("argv0") == "claude"]
            new = next((k for k, v in live_sessions().items() if pids and v["pid"] == pids[0]), None)
            if new and settled:  # 3 秒あけた 2 回の読みで同じ状態。これから出るダイアログはない
                acct = env_acct(pids[0])
                return f"moved (session {new[:8]})" if acct == to else f"FAILED: came back on {acct}"
            settled = bool(new)
            time.sleep(2)
            continue
        settled = False
    return f"NEEDS ATTENTION: not back at an empty prompt after 120s: {cmd}"

def plan(only=None):
    """(head, src, dst, need, movable [(s, pane, None)], skipped [(s, pane, why)]) を返す。やることがなければ文字列を返す。"""
    ranked = rank(False)
    unknown = [n for n, r, _ in ranked if r is None]
    if unknown:
        return f"no usage data yet for {', '.join(unknown)} on this machine: open one session there, then retry"
    scored = {n: sc for n, _, sc in ranked}
    total_sc = sum(scored.values())
    sessions = live_sessions()
    panes = pane_sessions(sessions)
    count = dict.fromkeys(scored, 0)
    for s in sessions.values():
        if s["acct"] in count:  # ログアウトしたアカウントのウィンドウは数えない
            count[s["acct"]] += 1
    n = sum(count.values())
    if not n or not total_sc:
        return "nothing to balance (no live sessions, or all accounts exhausted)"
    want = {a: round(n * scored[a] / total_sc) for a in count}
    head = (f"windows now: {', '.join(f'{a} {count[a]}' for a in count)}  ->  target: {', '.join(f'{a} {want[a]}' for a in count)}"
            f"  (scores {' / '.join(f'{scored[a]:.1f}' for a in count)})")
    dst = min(count, key=lambda a: count[a] - want[a])  # 一番足りないアカウントへ
    # 多すぎるアカウントすべてから移す。1 つだけだと、そこのウィンドウが全部忙しいとき他のアカウントの空いたウィンドウを移せない
    src = {a: count[a] - want[a] for a in sorted(count, key=lambda a: want[a] - count[a]) if a != dst and count[a] - want[a] > 1}
    if not src:  # 目標との差が 1 ウィンドウ以内ならそのままにする (行ったり来たりさせない)
        return head + "\nalready balanced"
    need = min(sum(src.values()), max(want[dst] - count[dst], 1))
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
    # 最近動いたものから先に。実際にアカウントの枠を使っているのはそういうウィンドウだから
    for sid, s in sorted(sessions.items(), key=lambda kv: -kv[1].get("statusUpdatedAt", 0)):
        if s["acct"] not in src:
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
    """1 回だけ回す (wait_h=0)。または wait_h 時間の間 1 分ごとに回し、ターン中やバックグラウンド shell があるウィンドウも
    安全になりしだい移す。釣り合ったとき、--max 回移し終えたとき、ずっと消えない理由 (loop、monitor、
    artifact の監視など) のウィンドウしか残っていないときに止まる。"""
    if apply:
        lock = open(f"{CACHE}/.balance.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit(f"another --balance --apply is already running (log: {CACHE}/balance.log)")
    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT):  # 途中の移動を終えてから止まる
        signal.signal(sig, lambda *_: stop.append(1))
    end, moved, first, touched, direction = time.time() + wait_h * 3600, 0, True, set(), None
    while not stop:
        r = plan(only)
        if isinstance(r, str):
            print(time.strftime("%H:%M:%S"), r, flush=True)
            return
        head, src, dst, need, cands, skipped = r
        if direction and (dst in direction[0] or direction[1] in src):  # 行き先が別のアカウントに変わるのはよい。戻すのはだめ
            print(time.strftime("%H:%M:%S"), f"target flipped to {'+'.join(src)} -> {dst} (usage changed); stopping instead of moving windows back", flush=True)
            return
        cands = [c for c in cands if c[1]["pane_id"] not in touched]  # 1 回の実行で各ウィンドウは 1 回だけ試す
        left, pick, lim = dict(src), [], min(need, PER_PASS, cap - moved) if cap else min(need, PER_PASS)
        for c in cands:  # 各アカウントから、目標を下回らない数だけ
            if len(pick) < lim and left[c[0]["acct"]] > 0:
                left[c[0]["acct"]] -= 1
                pick.append(c)
        waiting = [x for x in skipped if not x[2].startswith(PERMANENT)]
        if first or pick:
            print(time.strftime("%H:%M:%S"), head)
            print(f"move {len(pick)} of {need} wanted: {'+'.join(src)} -> {dst}")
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
            print(f"→swap-{letter(scored[0][0])}")
        return
    if args[:1] == ["--move"] and len(args) == 3 and args[2] in accounts():  # ペイン 1 つだけ。テストなどに使う
        sessions = live_sessions()
        sid, pane = next(((k, a) for k, a in pane_sessions(sessions).items() if a["pane_id"] == args[1]), (None, None))
        s = sessions.get(sid)
        if not (pane and s):
            sys.exit(f"no live Claude session in pane {args[1]}")
        if s["acct"] == args[2]:
            sys.exit(f"already on {args[2]}")
        end = time.time() + 3600 * float(os.environ.get("ACCT_PICK_MOVE_WAIT_H", 0))  # テスト用: ターンが終わるのを待つ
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
        if "--detach" in args:  # 呼び出した Claude のターンが終わっても動き続ける。出力は balance.log へ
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
        print(letter(best))
    elif args[0] == "--swap":
        os.execvp("python3", ["python3", f"{HOME}/.claude/scripts/swap.py", letter(best), *args[1:]])
    elif args[0] == "--run":
        if best == "codex":
            os.execvp("codex", ["codex", *args[1:]])
        print(f"starting on {best}", file=sys.stderr)
        os.execvpe("claude", ["claude", *args[1:]], acct_env(best))
    else:
        sys.exit(__doc__)


def selftest_state():
    """作った transcript で session_state を試す。移すときに作り直すべきものと、生き返らせてはいけないものを確かめる。"""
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
    # 上限で途切れたターン: 続けさせる。起きた loop のターンが途切れたら loop も残す。ちゃんと終わった loop は生き返らせない
    say = lambda k, **kw: {"type": "assistant", "timestamp": ts(k), "message": {"model": "m", "stop_reason": "end_turn", "content": []}, **kw}
    fire = {"type": "system", "subtype": "scheduled_task_fire", "timestamp": ts(100), "content": "Claude resuming /loop wakeup (x)"}
    err, synth = say(200, isApiErrorMessage=True), say(210, message={"model": "<synthetic>", "content": []})
    loop = [use(15, "w1", "ScheduleWakeup", {"prompt": "loop"}), res(16, "w1", {"scheduledFor": (t0 + 100) * 1000}), say(17), fire]
    stop = {"type": "user", "timestamp": ts(220), "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}

    def state(rs):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as g:
            g.write("\n".join(json.dumps(r, separators=(",", ":")) for r in rs))
        try:
            return session_state(g.name, int(t0 * 1000))
        finally:
            os.unlink(g.name)
    c = state(loop + [err, synth])
    assert c["cut"] and c["wakeup"]["prompt"] == "loop" and wake_delay(c["wakeup"]) == 1200
    assert exit_dialog_filter(["The following will stop when you exit:", "scheduled task · wakes in 16m · loop", "❯ 1. Exit and stop tasks"], c)[0]["wakeup"]
    assert "continue that work now" in rearm_prompt(c, "claude-c", c["cwd"])
    assert state(loop + [say(150), err])["wakeup"] is None  # loop は終わっていた。途切れたのは別のターン
    assert state(loop + [err, say(230)])["cut"] is False and state(loop + [err, stop])["cut"] is False
    assert rearm_prompt({**c, "wakeup": None}, "claude-c", c["cwd"]) and rearm_prompt({**c, "wakeup": None, "cut": False}, "claude-c", c["cwd"]) is None
    lim, unk = exit_dialog_filter(rows, st)  # cron "keep" は一覧にない。メニューから止めたもの -> 作り直さない
    assert unk is None and lim["crons"] == [] and len(lim["monitors"]) == 1 and lim["wakeup"]
    assert exit_dialog_filter(rows[:2] + ["shell · npm run dev"] + rows[4:], st) == (None, "shell · npm run dev")


def selftest_poll():
    import tempfile
    ok = ["until ssh -o ConnectTimeout=8 host1 'grep -q DONE ~/x 2>/dev/null'; do sleep 300; done; ssh host1 'cat ~/x'",
          "until gh pr view 4327 -R o/r --json s --jq '[.s[]|select(.n==\"lint\")]|.[0]' | grep -qE 'SUCCESS|FAILURE'; do sleep 20; done",
          "for r in 1 2; do until [ \"$(gh run view $r -R o/r --json jobs --jq '[.jobs[]|.status][0]' 2>/dev/null)\" = \"completed\" ]; do sleep 120; done; echo \"done $r\"; done",
          "while python3 ~/.claude/skills/offload/fuq.py status 735 2>&1 | grep -q \"#735  *\\(queued\\|running\\)\"; do /bin/sleep 30; done",
          "CS=c; until timeout 60 gh codespace ssh -c $CS -- 'kubectl -n p logs x 2>&1 | grep -q \"^== pile\"'; do sleep 30; done",
          "python3 ~/.claude/skills/offload/fuq.py wait 729 2>&1 | tail -4",
          "uv run --project ~/repo/polaris-dashboard --no-sync python -m polaris_jobctl wait 12 2>&1 | tail -4",
          "cd ~/repo/polaris-dashboard && just wait 12",
          "ssh h 'tail -n +1 -F ~/a.log' | grep -E --line-buffered \"a:|b|Traceback\"",
          "until [ \"$(gh codespace ssh -c c -- 'kubectl get job j -o jsonpath=\"{.s}\"' 2>/dev/null)\" != \"\" ]; do sleep 300; done",
          "s=; while sleep 300; do s=$(gh api graphql -f query='{r{p}}' --jq '.r|\"\\(.p)\"' 2>/dev/null); echo \"$s\" | grep -qE '^MERGED' && break; done",
          "end=$(( $(date +%s) + 60 )); while [ $(date +%s) -lt $end ]; do sleep 5; done"]
    bad = ["until false; do sleep 1; done; rm -rf ~/x",
           "until ssh h 'test -f a'; do sleep 5; done; ssh h rm a",
           "until ssh h 'test -f a'; do sleep 5; done; ssh h 'rm a'",
           "while true; do echo x > out.log; sleep 5; done",
           "until gh pr view 1 --json s; do sleep 5; done; gh pr merge 1",
           "until gh api graphql -f query='mutation{x}'; do sleep 5; done",
           "while sleep 5; do echo \"$(rm a)\"; done",
           "while sleep 5; do kubectl delete pod x; done",
           "caffeinate -i ./hold.sh 1 > w.log 2>&1",
           "until ! pgrep x; do sleep 5; done; ./submit.sh",
           "until timeout 60 gh codespace ssh -c c -- \"bash -lc 'bash ~/s.sh'\"; do sleep 5; done",
           "while sleep 5; do find / -name x -delete; done",
           "ssh h 'cd ~/s && ./empty.sh a'",
           "for i in $(seq 1 9); do n=$(gh api graphql -f query='{q}' --jq '.n'); [ \"$n\" = 0 ] && break; sleep 60; done; gh pr merge 4 --admin",
           "until ssh h 'test -f a'; do sleep 5; done; ssh h '~/.venv/bin/python -c \"print(1)\"'"]
    for c in ok:
        assert poll_loop(c), c
    bad += ["while sleep 5; do \"./submit.sh\" --go; done", "while sleep 5; do $CMD; done",  # 12/14 レビューで見つかった穴
            "while sleep 60; do gh codespace ssh -c c 'kubectl delete job x'; done", "gh codespace ssh -c c rm x; sleep 1",
            "while sleep 5; do gh api repos/o/r/issues/1/comments -f body=hi; done", "while sleep 5; do gh api -XPUT repos/o/r/pulls/1/merge; done",
            "while sleep 5; do gh api graphql -F query=@m.graphql; done", "while sleep 5; do gh api graphql -f query='mut''ation{x}'; done",
            "until ssh h true; do sleep 5; done; sed -n '1e ./run.sh' f", "while sleep 5; do awk 'BEGIN{system(\"rm x\")}'; done",
            "while sleep 5; do ssh -oProxyCommand=./run.sh h true; done", "while sleep 5; do ./x ]; done", "while sleep 5; do sort -o out in; done",
            "while sleep 5; do kubectl cordon n get; done", "while sleep 5; do echo $'a\\'b'; ./x; done", "until false; do sleep 1; done; for ./run.sh"]
    bad += ["uv run --project d python -m polaris_jobctl wait 1; uv run x.py", "while sleep 5; do uv run python -m polaris_jobctl submit x; done",
            "just wait 1 && just submit x", "while sleep 5; do uv run --with evil python -m polaris_jobctl status 1; done"]
    for c in bad:
        assert not poll_loop(c), c
    # 移す: 待つだけのループは exit ダイアログの shell 項目 (description) と結び付け、作り直す Bash として伝える
    loop = {"command": ok[0], "description": "Wait for DONE", "run_in_background": True}
    st = {"crons": [], "monitors": [], "wakeup": None, "monitor_cmds": [], "bg": [loop, {"command": "npm run dev", "description": "dev"}], "polls": [loop]}
    w = lambda c: f"/bin/zsh -c source /x/shell-snapshots/s.sh && eval '{c}' < /dev/null && pwd -P >| /tmp/c-cwd"
    esc = lambda c: c.replace("\n", "\\012").replace("'", "'\\''")
    assert split_shells([w(esc(ok[0])), w("npm run dev")], st) == ([loop], [w("npm run dev")])
    rows = ["Background work is running", "The following will stop when you exit:", "shell · Wait for DONE", "❯ 1. Exit and stop tasks", "3. Stay"]
    lim, unk = exit_dialog_filter(rows, st)
    assert unk is None and lim["polls"] == [loop]
    assert '"run_in_background": true' in rearm_prompt(lim, "claude-c", "/w")
    assert exit_dialog_filter(rows[:2] + ["shell · dev"] + rows[3:], st) == (None, "shell · dev")
    other = "shell · Wait for DONE then merge"  # 名前の先頭が同じ別の shell は取り違えない。… で切られた表示は前方一致でよい
    assert exit_dialog_filter(rows[:2] + [other] + rows[3:], st) == (None, other)
    assert exit_dialog_filter(rows[:2] + ["shell · Wait for D…"] + rows[3:], st)[0]["polls"] == [loop]
    # 上限で止まったセッションの動いている shell: Claude だけを終わらせて引き継ぐ
    with tempfile.NamedTemporaryFile("w", delete=False) as f:
        q = subprocess.Popen(["sleep", "30"], stdout=f, stderr=f, start_new_session=True)
        r = subprocess.Popen(["sleep", "30"], stdout=subprocess.PIPE, start_new_session=True)
    try:
        cut = {"cut": True, "crons": [], "monitors": []}
        got = handover({q.pid: "job"}, ["job"], cut)
        assert got and got[0][0] == q.pid and os.path.samefile(got[0][1], f.name), got
        assert handover({q.pid: "job"}, ["job"], {**cut, "cut": False}) is None
        assert handover({r.pid: "job"}, ["job"], cut) is None  # 出力が親へのパイプ。親が終わると壊れる
    finally:
        q.kill(), r.kill(), os.unlink(f.name)
    assert poll_loop(watch(5, "/a b")["command"])
    assert "don't start it again" in rearm_prompt({**lim, "kept": [(5, "/x", "job")]}, "claude-c", "/w")
    assert rearm_bash({**loop, "_cwd": "/w/a b"}) == "cd '/w/a b' && " + loop["command"]


def selftest():
    selftest_state()
    selftest_poll()
    w = lambda c: f"/bin/zsh -c source /x/shell-snapshots/s.sh && eval '{c}' < /dev/null && pwd -P >| /tmp/c-cwd"
    mon = "x=$(kubectl get pods 2>/dev/null)\nwhile true; do echo 'a b'; sleep 5; done"
    shown = mon.replace("\n", "\\012").replace("'", "'\"'\"'")
    assert bg_shells([w(shown)], [mon]) == []                      # monitor そのもの
    assert bg_shells([w(shown), w(shown)], [mon]) == [w(shown)]    # 同じコマンドのバックグラウンド shell は shell のまま
    assert bg_shells([w("npm run dev")], [mon]) == [w("npm run dev")]
    assert bg_shells([w(mon.replace("\n", "\\012").replace("'", "'\\''"))], [mon]) == []
    now = 1_800_000_000
    assert window(40, now + 100, WEEK, now) == (40.0, 100)
    assert window(40, now - 1, WEEK, now) == (0.0, WEEK)  # リセット済み → 空
    w = lambda u, r: {"seven_day": {"used_percentage": u, "resets_at": r}}
    T, N = now, now + WEEK
    assert merge(w(50, T), w(30, T)) == w(50, T)  # 古いセッションは値を下げられない
    assert merge(w(50, T), w(60, T)) == w(60, T)
    assert merge(w(50, T), w(30, T - 60)) == w(50, T)  # リセット時刻の揺れ: 同じ枠
    assert merge(w(50, T), w(5, N)) == w(5, N)   # 新しい枠に置き換わる
    assert merge(w(5, N), w(90, T)) == w(5, N)   # 古い枠は無視する
    assert score((60, 86400, 10, 0)) > score((20, 6 * 86400, 10, 0))  # 残り 40%/1 日 は 残り 80%/6 日 より上
    assert score((10, 86400, 95, 0)) == 0  # 5h 枠を使い切った
    global CACHE
    import tempfile
    CACHE = tempfile.mkdtemp()
    assert acct_of_dir(f"{HOME}/.claude-c2/") == "claude-c2" and acct_of_dir(f"{HOME}/.claude-c") == "claude-c"
    assert acct_of_dir("") == acct_of_dir(f"{HOME}/.claude") == acct_of_dir(f"{HOME}/.claude-personal") == "claude"
    assert [letter(a) for a in ("claude", "claude-c", "claude-c2", "codex")] == ["a", "c", "c2", "x"]
    assert envp("claude-c2").endswith("/.claude-c2") and acct_env("claude-c2", {})["CLAUDE_CONFIG_DIR"].endswith("/.claude-c2")
    record("claude", {"rate_limits": {"five_hour": {"used_percentage": 9, "resets_at": time.time() + 99 * 3600}}})
    assert load("claude") is None  # ありえない先のリセットは無視する
    import tempfile as _t
    cfg = os.path.join(_t.mkdtemp(), "config.toml")
    assert polaris_jobs("s", cfg) is False  # 設定が無い -> 何も無い
    open(cfg, "w").write('username = "u"\napi_url = "http://127.0.0.1:9"\n')
    assert polaris_jobs("s", cfg) is False  # API に届かない -> 調べようがない -> 邪魔しない
    print("selftest ok")


if __name__ == "__main__":
    selftest() if sys.argv[1:] == ["--selftest"] else main()
