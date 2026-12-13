#!/usr/bin/env python3
"""レート制限・使用量制限で止まった Claude（claude / claude-c）と Codex のセッションを、制限が戻ったあとに再開する。

usage: rl_resume.py tick [--dry]   launchd（dev.fu.rl-resume）が 2 分ごとに呼ぶ。--dry: 何をするか表示するだけ
       rl_resume.py hook           Claude の StopFailure hook。失敗したセッションがどのアカウントで動いているかを記録する
       rl_resume.py status         いま待っているセッションと、ログの最後の数行を出す

止まったセッションは hook ではなく transcript そのものから探す。だから、この機械がスリープ中に制限にかかったもの、
`-p` の実行、subagent を使わない headless ジョブ、Codex も拾える。
  Claude: 会話の最後のエントリが、error が "rate_limit" の合成 API エラー（または 529 overload）。
          リセット時刻はその quotaLimits.resetsAt。
  Codex:  最後のターンが task_complete.error.codex_error_info（usage_limit_exceeded など）で終わっている。
          リセット時刻は、100% に達した rate_limits ウィンドウのうち最新のもの。分からなければ backoff。
リセット + 猶予を過ぎたら、次のようにする（Claude 自身の「<reset> に自動で続ける」が先に動けるよう 5 分待つ）。
  herdr の pane で対話中、プロンプトが空、フォーカスなし -> そこに "continue" と打つ
  プロセスが無い、対話型        -> herdr に新しいタブを開いてセッションを再開し、"continue" を送る
                                  （herdr サーバーが無ければ headless の `-p --resume`）
  プロセスが無い、headless（-p / codex exec） -> `claude -p --resume <id> continue` / `codex exec resume <id> continue`
headless の実行は、RL_RESUME=0 で起動されていなければ再実行する（再実行に足すフラグは RL_RESUME_ARGS）。
各セッションは backoff（15 分から倍々、上限 4 時間）をはさんで、連続 MAX_TRIES 回まで、エラーから HORIZON 以内に
限ってやり直す。ターンが 1 回成功すれば記録は消える。1 回の実行で動くのは PER_TICK 件まで（再開のたびに context
全体を読み直すため）。ずっと除外するには、SKIP_FILE にセッション id か、ディレクトリ配下をまとめて外す
`cwd:<path>` の行を書く（hook の無い `codex exec` を外す方法はこれしかない）。
"""
import calendar, fcntl, glob, json, os, re, shlex, subprocess, sys, time

sys.dont_write_bytecode = True  # このディレクトリは dotfiles の checkout。.pyc ができると install.sh がそれまで $HOME にリンクしてしまう
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import acct_pick as ap  # herdr の pane 用ヘルパー。/balance と共用

HOME = os.path.expanduser("~")
DIR = f"{HOME}/.claude/cache/rl-resume"
STATE, ACCTS, LOG, SKIP_FILE = f"{DIR}/state.json", f"{DIR}/hook", f"{DIR}/log", f"{DIR}/skip"
SCAN_CACHE = f"{DIR}/scan-cache-v3.json"  # キャッシュする項目を変えたら番号を上げる
HORIZON = 8 * 86400      # 週の制限は、かかってから最大 7 日後に戻る
GRACE_LIVE, GRACE = 300, 60
MAX_TRIES, PER_TICK = 8, 3
NUDGE = "continue"
CLAUDE_ERRORS = ("rate_limit",)
AUTO_ARMED = re.compile(r"[Cc]ontinu\w* automatically")  # Claude 自身の待機が仕掛けてある（「…at 5:50pm」/「…in 3h」）
CODEX_ERRORS = re.compile(r"usage_limit|rate_limit|quota|overload|capacity", re.I)


def log(msg):
    line = time.strftime("%m-%d %H:%M:%S ") + msg
    if sys.stdout.isatty():  # launchd の下では stdout は launchd.out。同じ行を二度書かない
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
    return float(calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))) if ts else 0.0  # UTC として読む


def tail_lines(path, size=512 * 1024):
    with open(path, "rb") as f:
        f.seek(0, 2)
        n = f.tell()
        f.seek(max(0, n - size))
        data = f.read().decode("utf-8", "replace").splitlines()
    return data[1:] if n > size else data  # 先頭行は途中で切れているかもしれない


# ---------- Claude ----------

def local_command(d):
    """エラーのあとに打ったスラッシュコマンド（/usage、/rate-limit-options など）は新しいターンではない。"""
    c = (d.get("message") or {}).get("content")
    return d.get("isMeta") or (d.get("type") == "user" and isinstance(c, str)
                               and c.lstrip().startswith(("<local-command", "<command-name>", "<command-message>")))


def claude_stuck(path):
    """会話の最後のエントリがレート制限の API エラーなら、そのセッションの dict を返す。違えば None。"""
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
    """このセッション id で動いているプロセス（対話型か -p）のセッションファイルの dict を返す。無ければ None。"""
    for f in glob.glob(f"{HOME}/.claude/sessions/*.json"):
        d = jload(f, {})
        if d.get("sessionId") == sid and isinstance(d.get("pid"), int) and ap.alive(d["pid"]) \
                and "claude" in ap.sh("ps", "-o", "command=", "-p", str(d["pid"])).stdout:  # pid が別のプロセスに使い回されていない
            return d
    return None


def claude_acct(s, live):
    if live:
        return ap.env_acct(live["pid"])
    rec = hook_rec(s["id"])
    if rec.get("acct"):
        return rec["acct"]
    for a in ("claude", "claude-c"):  # キャッシュ上のウィンドウが、このエラーの示す時刻に戻るアカウント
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
        return "wait: このセッションの headless 実行がまだ動いている"
    if live:
        pane = ap.pane_sessions({s["id"]: live}).get(s["id"])
        if not pane:
            return "NEEDS ATTENTION: herdr の外の端末で止まっている。そこで 'continue' と打つ"
        p = pane["pane_id"]
        if jload(f"{HOME}/.claude/sessions/{live['pid']}.json", {}).get("status") not in ("idle", "shell", None):  # shell は idle と同じ。バックグラウンドのシェルが動いているだけ
            return "wait: 実行中"
        if ap.prompt_text(p) != "" or ap.focused(p):
            return "wait: プロンプトに文字がある / その pane を使っている"
        if not dry:
            ap.sh("herdr", "pane", "run", p, NUDGE)
        return f"continued: pane {p} で続けた"
    cwd = s["cwd"] if os.path.isdir(s["cwd"]) else HOME
    envp = f"CLAUDE_CONFIG_DIR={shlex.quote(HOME + '/.claude-c')}" if acct == "claude-c" else "env -u CLAUDE_CONFIG_DIR"
    if not s["headless"]:
        if herdr_up():
            cmd = f"cd {shlex.quote(cwd)} && {envp} claude --resume {s['id']}"
            if dry:
                return f"would: herdr のタブを開く: {cmd}"
            return revive_in_tab(cmd, cwd, lambda p: ap.finish(p, acct, cmd))
        if s["now"] < max(s["due"], BOOT) + 1800:
            return "wait: herdr が動いていない（再起動の直後なら、まだ起動中かもしれない）"
        # 30 分たっても herdr が無い。何もしないよりは headless で仕事を進める
    rec = hook_rec(s["id"])
    if rec.get("optout"):  # RL_RESUME=0 で起動された。呼び出し元が自分でやり直す
        return f"NOTICE: headless の実行が制限で止まった。RL_RESUME=0 で起動されたので再実行しない"
    # 元のフラグはどこにも記録されていない。権限とモデルは settings.json から、それ以外は
    # 起動時に設定した RL_RESUME_ARGS から取る
    argv = ["claude", "-p", *shlex.split(rec.get("args", "")), "--resume", s["id"], NUDGE]
    if dry:
        return f"would: headless で実行する: {' '.join(map(shlex.quote, argv))}"
    spawn(argv, cwd, claude_env(acct), s["id"])
    return f"resumed: {acct} で headless 再開した（出力: {DIR}/run-{s['id'][:8]}.log）"


# ---------- Codex ----------

def codex_stuck(path):
    last_turn, rl = None, None
    with open(path, errors="replace") as f:
        meta = (json.loads(f.readline()).get("payload") or {})  # session_meta は必ず 1 行目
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
    if s["headless"]:  # `codex exec resume` は、その実行で保存した cwd と sandbox をそのまま使う
        if dry:
            return f"would: headless で実行する: codex exec resume {s['id']} {NUDGE}"
        spawn(["codex", "exec", "resume", s["id"], NUDGE], cwd, dict(os.environ), s["id"])
        return f"resumed: headless で再開した: codex exec resume {s['id']}（出力: {DIR}/run-{s['id'][:8]}.log）"
    # Codex TUI のスレッド id は外から見えない（rollout を書くのは app-server デーモンで、その DB に pid は無い）。
    # pane をこのスレッドとみなすのは、スレッドの cwd で動いていて、最後の数行にこのエラーが出ていて、
    # 同じ cwd で止まった Codex スレッドがほかに無いときだけ。その cwd に条件の合わない codex ウィンドウがあれば、人に頼む。
    needle = s["text"][:40]
    panes = [a for a in (ap.herdr("agent", "list") or {}).get("agents", [])
             if a.get("agent") == "codex" and os.path.realpath(a.get("foreground_cwd") or "") == os.path.realpath(cwd)]
    hit = [a for a in panes if needle and needle in ap.sh("herdr", "pane", "read", a["pane_id"], "--source", "visible", "--lines", "15").stdout]
    if len(hit) == 1 and s.get("cwd_unique"):
        a = hit[0]
        if a.get("agent_status") == "working" or a.get("focused"):
            return "wait: codex の pane が実行中 / その pane を使っている"
        if not dry:
            ap.sh("herdr", "pane", "run", a["pane_id"], NUDGE)
        return f"continued: codex の pane {a['pane_id']} で続けた"
    if hit or panes or codex_tui_in(cwd):
        return f"NEEDS ATTENTION: codex セッション {s['id'][:8]}（{cwd}）が制限で止まった。どの codex ウィンドウか分からない。そこで '{NUDGE}' と打つか、次を実行する: codex resume {s['id']}"
    if not herdr_up():
        return f"NEEDS ATTENTION: codex セッション {s['id'][:8]} が制限で止まり、herdr が動いていない。次を実行する: cd {shlex.quote(cwd)} && codex resume {s['id']}"
    cmd = f"cd {shlex.quote(cwd)} && codex resume {s['id']}"
    if dry:
        return f"would: herdr のタブを開く: {cmd}"
    return revive_in_tab(cmd, cwd, codex_ready)


def codex_tui_in(cwd):
    """この cwd で動いている codex TUI がどこかにあるか（herdr の外も含む）。あれば同じスレッドに 2 つ目を開かない。"""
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


# ---------- 共通 ----------

def herdr_up():
    return ap.sh("herdr", "status", "server").stdout.find("running") >= 0


def revive_in_tab(cmd, cwd, ready):
    t = ap.herdr("tab", "create", "--cwd", cwd, "--label", "rl-resume", "--no-focus")
    if not t:
        return "FAILED: herdr のタブを作れなかった"
    p = t["root_pane"]["pane_id"]
    ap.sh("herdr", "pane", "run", p, cmd)
    r = ready(p)
    if r is not True and not str(r).startswith("moved"):
        # 起動しかけのコピーを残さない。残すと、次の試行が同じセッションで 2 つ目を開いてしまう
        ap.sh("herdr", "pane", "send-keys", p, "C-c")
        time.sleep(1)
        ap.sh("herdr", "pane", "send-keys", p, "C-c")
        time.sleep(2)
        ap.sh("herdr", "pane", "close", p)
        return f"FAILED: 再開してもプロンプトまで進まなかった（{r}）。そのタブは閉じた。backoff をはさんでやり直す"
    if AUTO_ARMED.search(ap.sh("herdr", "pane", "read", p, "--source", "visible", "--lines", "15").stdout):
        return f"resumed: 新しい herdr タブ（pane {p}）で再開した。まだ制限中なので、セッション自身の自動再開が仕掛けてある"
    ap.sh("herdr", "pane", "run", p, NUDGE)
    return f"resumed: 新しい herdr タブ（pane {p}）で再開した"


def spawn(argv, cwd, env, sid):
    out = open(f"{DIR}/run-{sid[:8]}.log", "a")
    subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def scan(now):
    """止まったセッションを返す。ファイルを読み直すのは mtime が変わったときだけ（キャッシュは SCAN_CACHE）。"""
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
                except Exception:  # おかしな transcript が 1 つあってもスキャンを止めない
                    s, forks = None, []
            new[f] = [m, s, forks]
            superseded.update(forks)
            if s:
                found.append(s)
    jsave(SCAN_CACHE, new)
    # fork や「Copy to … and continue」のコピーは、新しい id で会話を続ける。元のセッションは決して再開しない
    return [s for s in found if s["id"] and now - s["at"] < HORIZON and s["id"] not in superseded]


def forked_from(path):
    with open(path, "rb") as f:
        head = f.read(256 * 1024).decode("utf-8", "replace")
    return sorted(set(re.findall(r'"forkedFrom":\{"sessionId":"([0-9a-f-]{36})"', head)))


def due(s, st, now):
    """いつ動くかを返す。リセット（+猶予）を過ぎ、かつ前回の試行から backoff の時間がたったあと。"""
    if s["kind"] == "claude" and not s["headless"]:
        # Claude 自身のタイマーはリセット時刻に動く。その間 Mac がスリープしていたら、起きた直後に動く。そちらを先に動かす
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
        return  # 前の tick がまだ動いている
    now = float(os.environ.get("RL_NOW") or time.time())  # RL_NOW: テスト用に時刻を上書きする
    state, skip = jload(STATE, {}), set(open(SKIP_FILE).read().split()) if os.path.exists(SKIP_FILE) else set()
    stuck = {s["id"]: s for s in scan(now)}
    from collections import Counter
    real = lambda s: os.path.realpath(s["cwd"])
    codex_cwds = Counter(real(s) for s in stuck.values() if s["kind"] == "codex" and s["id"] not in skip)
    for s in stuck.values():
        s["cwd_unique"] = codex_cwds[real(s)] == 1
    for sid in list(state):  # その後ターンが成功した（または HORIZON を過ぎた）。記録を消す
        if sid not in stuck:
            if not dry:
                log(f"{sid[:8]} cleared（再び動いた、または HORIZON の外）。試行 {state[sid].get('tries', 0)} 回")
            del state[sid]
    acted = 0
    for s in sorted(stuck.values(), key=lambda s: s["at"]):
        if s["id"] in skip or any(under(s["cwd"], c[4:]) for c in skip if c.startswith("cwd:")):
            continue
        st = state.setdefault(s["id"], {})
        if st.get("tries", 0) >= MAX_TRIES:
            if not st.get("gave_up"):
                st["gave_up"] = True
                log(f"{s['id'][:8]} GAVE UP（{MAX_TRIES} 回試した）: {s['text']}")
                notify(f"{s['kind']} {s['id'][:8]}（{s['cwd']}）の再開をあきらめた")
            continue
        s["due"], s["now"] = due(s, st, now), now
        if now < s["due"] or acted >= PER_TICK:
            continue
        try:
            res = (act_claude if s["kind"] == "claude" else act_codex)(s, dry)
        except Exception as e:  # 1 つのセッションが失敗しても、ほかは止めない
            res = f"FAILED: {type(e).__name__}: {e}"
        if res.startswith("wait"):
            if dry:
                log(f"[dry] {s['kind']} {s['id'][:8]}: {res}")
            elif now - st.setdefault("waiting_since", now) > 1800 and not st.get("told_wait"):
                st["told_wait"] = True  # たとえば pane にダイアログが開いたままのとき。1 回だけ知らせる
                log(f"{s['kind']} {s['id'][:8]}: 30 分たってもまだ待っている: {res}")
                notify(f"{s['id'][:8]} はまだ続けられない: {res}")
                jsave(STATE, state)
            continue
        log(f"{'[dry] ' if dry else ''}{s['kind']} {s['id'][:8]} ({s['cwd']}): {res}")
        if dry:
            continue
        acted += 1
        st.update(tries=st.get("tries", 0) + 1, last=now, err=s["err"])
        st.pop("waiting_since", None)
        if res.startswith("NOTICE"):  # このセッションにはこれ以上何もしない
            st["tries"] = MAX_TRIES
            st["gave_up"] = True
        jsave(STATE, state)  # すぐ保存する。この後で何が失敗しても、次の tick に同じ動作を繰り返させない
        if res.startswith(("NEEDS ATTENTION", "NOTICE")) and not st.get("told"):
            st["told"] = True
            jsave(STATE, state)
            notify(res[:200])
    if not dry:
        jsave(STATE, state)


def hook():
    """StopFailure 用。transcript に書かれないことを記録する。アカウントと、headless の呼び出し元が再実行を望むかどうか
    （RL_RESUME=0 なら headless の再実行をしない。再実行に足すフラグは RL_RESUME_ARGS）。hook は一斉に動くので、セッションごとに 1 ファイルにする。"""
    try:
        sid = json.load(sys.stdin)["session_id"]
        if not re.fullmatch(r"[0-9a-f-]{36}", sid):
            return
        os.makedirs(ACCTS, exist_ok=True)
        jsave(f"{ACCTS}/{sid}.json", {
            "acct": "claude-c" if os.environ.get("CLAUDE_CONFIG_DIR", "").rstrip("/").endswith("/.claude-c") else "claude",
            "optout": os.environ.get("RL_RESUME") == "0", "args": os.environ.get("RL_RESUME_ARGS", "")})
    except Exception:
        pass  # hook が本来の処理を邪魔することは決してあってはならない


def hook_rec(sid):
    return jload(f"{ACCTS}/{sid}.json", {})


def status():
    os.makedirs(DIR, exist_ok=True)
    now = float(os.environ.get("RL_NOW") or time.time())  # RL_NOW: テスト用に時刻を上書きする
    state = jload(STATE, {})
    for s in scan(now):
        st = state.get(s["id"], {})
        when = time.strftime("%m-%d %H:%M", time.localtime(due(s, st, now)))
        print(f"{s['kind']:6} {s['id'][:8]} tries={st.get('tries', 0)} next={when} {'headless' if s['headless'] else '対話型'} {s['cwd']}  {s['text'][:60]}")
    sys.stdout.flush()
    os.system(f"tail -15 {shlex.quote(LOG)} 2>/dev/null")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    hook() if cmd == "hook" else tick("--dry" in sys.argv) if cmd == "tick" else status()
