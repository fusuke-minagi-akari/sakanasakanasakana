#!/usr/bin/env python3
"""自律モード（/loop・/overnight・「work independently」など）のセッションを、人の返事待ちで止めない。claude / claude-c / claude-c2 / codex 共通。

usage: autopilot.py hook [--codex]   hook（UserPromptSubmit・PreToolUse・PermissionRequest・Stop・StopFailure）
       autopilot.py tick [--dry]     launchd（dev.fu.autopilot）が 60 秒ごとに呼ぶ。hook で拾えない分を herdr の pane で拾う
       autopilot.py on|off [SID]     このセッションを自律モードにする / 終える（プロンプトに「autopilot on|off」と打っても同じ）
       autopilot.py resume [分]       ディスク満杯で止まったセッションを今すぐ続けさせる（直近 N 分に止まったもの。既定 60）
       autopilot.py status | selftest

自律モードの間だけ:
  質問（AskUserQuestion）      -> 一番上の選択肢で答える
  許可の確認                   -> 許可する（settings の deny はそのまま効く）
  次の起動を決めずにターン終了 -> 止めずに続けさせる。終わったら ScheduleWakeup stop:true か `autopilot.py off`
  始める言葉は intent()。人が off にしたら、予約済みの起動では戻らない。Esc を押したら tick は起こさない
  ダイアログのまま / 黙って停止 -> tick が Enter を押す / 続けるよう打つ
例外: 実機を動かす・消す・force push は、見ている人がいないので許可せず、「飛ばして次へ進め」と返す（止まりはしない）。
ディスクが一杯になったら、tick がメモリ上で待ち、空いたら止まったセッションを続けさせる（一杯の間は何も書けないため）。
使用量制限で止まったものは rl_resume.py の担当。
"""
import calendar, glob, hashlib, json, os, re, shutil, subprocess, sys, time

sys.dont_write_bytecode = True  # dotfiles の checkout に .pyc を作らない
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

HOME = os.path.expanduser("~")
DIR = os.environ.get("AUTOPILOT_DIR") or f"{HOME}/.claude/cache/autopilot"
ME = "python3 ~/.claude/scripts/autopilot.py"
TAG = "[autopilot]"
MAX_BLOCKS, MAX_NUDGES = 50, 5  # 人の入力も ScheduleWakeup も無いまま続けさせる回数の上限（空回り対策）

FULL, ROOM = 0.5, 1.0  # 空きがこれ (GB) を切ったら満杯、ここまで戻ったら再開（FULL より上で 5 分続いても再開）。12/25 は 0.12 GB で Bash が起動しなくなった
# このパソコンの満杯だけ。ssh 先の "No space left on device" は数えない
DISK_ERR = re.compile(r"this computer's disk is full|ENOSPC: no space left on device", re.I)
DISK = re.compile(r"ENOSPC|No space left on device|disk (is|was|ran) full|disk full|ディスクが(一杯|いっぱい|満杯)", re.I)

# 60 日分の実際のプロンプトで調整した（/loop は文末や途中に書くことがほとんど）
CMD = re.compile(r"(?<![\w/~.\-\"'`“「])[/$](?:[\w./-]+:)?(loop|overnight|goal)\b(?![/\w-])", re.I)
PHRASE = re.compile(
    r"(?<![\"'`“「])\b(work|working|keep going|proceed|resume|run)\b[^.?\n]{0,60}\bindep\w+"
    r"|(?<![\"'`“「])\b(work|working|keep going|resume)\b[^.?\n]{0,60}\b(next|another|rest of)\b[^.?\n]{0,6}(\d+ ?h|\d+ min|today|the day|night)"
    r"|(?<![\"'`“「])\bwork (autonomously|on your own)\b|without (ever )?(stopping|asking)|(don.?t|never) stop to ask|自走して(?!い)|自律モードで", re.I)
ABOUT = re.compile(r"\b(despite|can|could|does|did|do|make|made|makes) [^.\n]{0,60}\b(indep|autonom)|\b(not|don.?t|never) (work|run|keep)|\bphrases? like\b", re.I)
END = re.compile(r"\b(stop|cancel|end|turn off|disable)\b[^.\n]{0,30}\b(loop|autopilot)\b|\bautopilot\b.{0,4}\boff\b|^\s*/goal\s+(clear|stop|off|reset|none|cancel)\b", re.I)
ON = re.compile(r"^\s*/?(turn )?autopilot on\b", re.I)


def intent(p):
    """人が打ったプロンプトが自律モードを始める（"on"）/ 終える（"off"）/ どちらでもない（None）。"""
    p = re.sub(r"<pasted_content.*?</pasted_content[^>]*>", "", p, flags=re.S)  # 貼り付けた文は指示ではない
    if ON.search(p):
        return "on"
    cmds = {m[1].lower() for m in CMD.finditer(p)}
    if END.search(p) and cmds <= {"goal"}:
        return "off"
    if len(cmds) > 1:  # コマンドを並べた文は、使い方の話
        return None
    return "on" if cmds or (PHRASE.search(p) and not ABOUT.search(p)) else None


RISKY_CMD = re.compile(r"(^|[;&|(]|\bxargs|\bsudo)\s*rm(dir)?\s|\bgit\b[^\n;&|]*\bpush\b[^\n;&|]*(\s--force|\s-f\b)", re.M)
RISKY_ASK = re.compile(r"実機|\breal[- ](robot|arm|hardware)|physical (robot|arm)|--real\b|脱力|再通電|force[- ]push|削除|\bdelete\b|\brm -", re.I)

CHECK = (f"{TAG} Before ending: is every goal complete, or the user's time limit up? If you are stopping because of an open question, an approval "
         "(they are granted automatically now, including gh pr create) or a next step inside the user's goal, take the option you recommend and keep going. ")
RULES = (f"{TAG} This session is in autonomous mode and nobody is watching. Do not wait for answers or approval: take the option you "
         "would recommend, note it, and keep working. Approval prompts, including gh pr create, are granted automatically: run the command instead of handing it to the user. Do not move or connect to real robots, delete data or force-push unless "
         "the user already allowed it for this task; log those as 🙋 and go on with other work. If the user gave a time limit, stop when it is up.")
SKIP = (f"{TAG} Nobody is watching, so this was not approved: it looks like real hardware, deletion or a force push. Log it as a 🙋 item for "
        "the user and continue with other work. If it is none of those, or the user already allowed it for this task, decide yourself with the option you recommend.")


def finish(sid):  # id を明示する。codex を claude の中から起動すると、環境変数に両方の id がある
    return f"If every goal is really complete, the user's time limit is up, or the user asked to stop, run `{ME} off {sid}` and then stop."


def path(sid):
    return f"{DIR}/{re.sub(r'[^A-Za-z0-9._-]', '', sid)}.json"


def load(sid):
    try:
        return json.load(open(path(sid)))
    except (OSError, ValueError):
        return {}


def save(sid, st):
    """書けたら True。ディスクが一杯でも例外にしない（hook の返事のほうが大事）。前の state は壊れずに残る。"""
    tmp = f"{path(sid)}.{os.getpid()}"
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, path(sid))
        return True
    except OSError as e:
        log(f"{sid[:8]} state を書けない: {e.strerror}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def free_gb():
    return shutil.disk_usage(os.environ.get("AUTOPILOT_DISK") or HOME).free / 1e9  # 環境変数は試験用


def running(sid):
    for f in glob.glob(f"{HOME}/.claude/sessions/*.json"):
        try:
            d = json.JSONDecoder().raw_decode(open(f).read())[0]  # 満杯のとき壊れて、後ろに余分な } が付くことがある
            if d.get("sessionId") == sid:
                os.kill(d["pid"], 0)
                return True
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return False


def inherit(sid, transcript):
    """/balance などで別のアカウントに移すと session id が変わる。元の id の state を引き継ぐ。元がまだ動いているなら、ただの分岐なので引き継がない。"""
    if os.path.exists(path(sid)) or not transcript:
        return
    try:
        with open(os.path.expanduser(transcript), "rb") as f:
            m = re.search(rb'"forkedFrom":\{"sessionId":"([0-9a-f-]{36})"', f.read(256 * 1024))
    except OSError:
        return
    old = m and m[1].decode()
    if old and old != sid and load(old) and not running(old):
        save(sid, load(old))
        save(old, {})
        log(f"{sid[:8]} takes over from {old[:8]}")


def log(msg):
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(f"{DIR}/log", "a") as f:
            f.write(time.strftime("%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass  # ディスクが一杯


def notify(msg):
    subprocess.run(["osascript", "-e", f'display notification {json.dumps(msg, ensure_ascii=False)} with title "autopilot"'],
                   capture_output=True, timeout=10)


def out(event, **kw):
    return {"hookSpecificOutput": {"hookEventName": event, **kw}}


def handle(d, codex=False, now=None):
    """hook の入力 1 件に対する出力（dict）を返す。何もしないなら None。"""
    now, sid, ev = now or time.time(), d["session_id"], d["hook_event_name"]
    if not codex:
        inherit(sid, d.get("transcript_path"))
    st = load(sid)
    tool, inp = d.get("tool_name"), d.get("tool_input") or {}

    if ev == "UserPromptSubmit":
        p = d.get("prompt") or ""
        human = not re.sub(r"^\s*<pasted_content", "", p).lstrip().startswith(("<", TAG, "[balance]", "This session is being continued"))  # <task-notification> などは人の入力ではない
        want = intent(p) if human else None
        if human and st.get("self"):  # Claude が自分で off にしただけ。人が次の仕事を頼んだら、ScheduleWakeup でまた on になる
            st = {}
            save(sid, st)
        if st.get("off") and p.strip() == (st.get("wake") or "").strip():
            want = None  # off のあとに、前に予約した /loop が起動した。戻さない
        if want == "off":
            was = st.get("armed")
            save(sid, {"off": True, "wake": st.get("wake")})
            log(f"{sid[:8]} off: {p[:60]!r}")
            if was and load(sid).get("armed"):
                return {"systemMessage": f"{TAG} the disk is full, so this turns off by itself once there is space."}
            return {"systemMessage": f"{TAG} off"} if was else None
        new = want == "on" and not st.get("armed")
        if want == "on":
            if new:
                log(f"{sid[:8]} on: {p[:60]!r}")
            st["armed"] = True
            st.pop("off", None)
        if not st.get("armed"):
            return None
        st.update(kind="codex" if codex else "claude", cwd=d.get("cwd"), nudge_at=None, stopcheck=False, quiet=None, disk=None)
        if human:
            st.update(blocks=0, nudges=0)
        if not save(sid, st) and new:
            return {"systemMessage": f"{TAG} the disk is full, so this turns on by itself once there is space."}
        o = out(ev, additionalContext=f"{RULES} {finish(sid)}")
        if new:
            o["systemMessage"] = f"{TAG} on: questions and approvals are answered for you. Type 'autopilot off' to stop."
        return o

    if ev == "Interrupt":  # Esc を押した = 人がいる。勝手に起こさない
        if st.get("armed"):
            st.update(nudge_at=None, quiet="esc", disk=None)
            save(sid, st)
        return None

    if ev == "PreToolUse" and tool == "ScheduleWakeup" and not d.get("agent_id"):
        if not inp.get("stop"):
            st["wake"] = inp.get("prompt")
            if st.get("off"):  # 人が off にした。本人が入れ直すまで戻さない
                save(sid, st)
                return None
            if not st.get("armed"):
                log(f"{sid[:8]} on: ScheduleWakeup")
            st.update(armed=True, kind="claude", cwd=d.get("cwd"), blocks=0, nudges=0, stopcheck=False)
            save(sid, st)
        elif st.get("armed") and free_gb() < FULL:
            return out(ev, permissionDecision="deny", permissionDecisionReason=(
                f"{TAG} The disk is full. Do not end the loop and do not poll: just end your turn. You are resumed automatically once there is space."))
        elif st.get("armed") and not st.get("stopcheck"):  # 「決めてください」で終わるのを 1 回だけ確かめる
            st["stopcheck"] = True
            save(sid, st)
            return out(ev, permissionDecision="deny", permissionDecisionReason=CHECK + "If so, call ScheduleWakeup with stop:true again.")
        elif st.get("armed"):
            save(sid, {})
            log(f"{sid[:8]} off: loop finished")
        return None

    if not st.get("armed"):
        return None

    if ev == "PreToolUse" and tool == "AskUserQuestion":
        qs = inp.get("questions") or []
        if not qs or not all(q.get("options") for q in qs):
            return None
        top = {q["question"]: q["options"][0] for q in qs}
        if any(RISKY_ASK.search(f"{q} {o.get('label')} {o.get('description')}") for q, o in top.items()):
            log(f"{sid[:8]} question skipped (risky): {list(top)}")
            return out(ev, permissionDecision="deny", permissionDecisionReason=SKIP)
        ans = {q: o["label"] for q, o in top.items()}
        log(f"{sid[:8]} answered: {json.dumps(ans, ensure_ascii=False)}")
        return out(ev, permissionDecision="allow", updatedInput={**inp, "answers": ans})

    if ev == "PermissionRequest":
        if tool == "AskUserQuestion":
            return None  # PreToolUse で答えている
        cmd = str(inp.get("command") or "")
        if RISKY_CMD.search(cmd):
            log(f"{sid[:8]} denied: {cmd[:120]!r}")
            return out(ev, decision={"behavior": "deny", "message": SKIP})
        log(f"{sid[:8]} allowed: {tool} {cmd[:120]!r}")
        dec = {"behavior": "allow"}
        if tool == "ExitPlanMode":
            dec["updatedInput"] = inp
        return out(ev, decision=dec)

    if ev == "StopFailure":  # 使用量制限は rl_resume.py。それ以外の API エラーは 10 分後に tick が続けさせる
        limit = d.get("error") == "rate_limit"
        st.update(nudge_at=None if limit else now + 600, quiet="limit" if limit else None)
        save(sid, st)
        return None

    if ev == "Stop" and free_gb() < FULL:
        save(sid, {**st, "disk": now})  # 書けなくても、空いたときに wait_for_disk が印を付ける
        return None  # 何も実行できないので、続けさせてもトークンの無駄。空いたら tick が起こす

    if ev == "Stop":
        crons = d.get("session_crons") or []
        bg = [t for t in d.get("background_tasks") or [] if t.get("status") in ("running", "pending", None)]
        if crons:  # 1 回きりの起動は最長 1 時間後。それを過ぎても黙っていたら tick が起こす
            rec = any(c.get("recurring") for c in crons)
            st.update(nudge_at=None if rec else now + 4500, quiet="cron" if rec else None)
        elif bg:
            st["nudge_at"] = now + 2700
        elif st.get("blocks", 0) >= MAX_BLOCKS:
            save(sid, {})
            log(f"{sid[:8]} off: {MAX_BLOCKS} continues")
            notify(f"{sid[:8]} を {MAX_BLOCKS} 回続けさせたので止めた")
            return None
        else:
            st.update(blocks=st.get("blocks", 0) + 1, nudge_at=now + 900)
            save(sid, st)
            if codex and st["blocks"] % 8 == 0:
                return None  # Claude Code と違って Codex には連続の上限が無い。15 分休んで tick が起こす
            wait = ("If you are waiting for a job, wait for it with a blocking command instead of ending the turn. " if codex else
                    "If you are waiting for something, call ScheduleWakeup so you are woken up. ")
            return {"decision": "block", "reason": f"{TAG} Autonomous mode: do not stop here. If your last message asked something or offered "
                    f"a next step inside the user's goal, take the option you recommend and do it now. {wait}{finish(sid)}"}
        save(sid, st)
    return None


def patch(sid, **kw):
    """最新の state に kw だけを足す。もう自律モードでないか、書けなければ False。"""
    st = load(sid)
    if not st.get("armed"):
        return False
    return save(sid, {**st, **kw})


def dialog(screen):
    """画面の一番下の、先頭の選択肢が選ばれているメニュー。無ければ None。"""
    at = [m.start() for m in re.finditer(r"^[\s│]*[❯›>]\s*1[.)]\s", screen, re.M)]
    return screen[at[-1]:] if at else None


def armed_panes(ap):
    """自律モードのセッションのうち、herdr の pane が 1 つに決まるもの: (sid, state, pane の dict)"""
    armed = {os.path.basename(f)[:-5]: load(os.path.basename(f)[:-5]) for f in glob.glob(f"{DIR}/*.json")}
    armed = {k: v for k, v in armed.items() if v.get("armed")}
    if not armed:
        return
    panes = claude_panes(ap)
    if any(st.get("kind") == "codex" for st in armed.values()):
        panes.update(codex_panes(ap))
    for sid, st in armed.items():
        if sid in panes:
            yield sid, st, panes[sid]


def claude_panes(ap):
    """session id -> pane。herdr の session id は古いことがあるので pid で探す。ディスクが一杯になると Claude の sessions/*.json が
    壊れたまま更新されなくなる（12/25 に 4 つ）ので、pid で分からない pane だけ herdr の id を使う。"""
    panes = ap.pane_sessions(ap.live_sessions())
    known = {a["pane_id"] for a in panes.values()}
    for a in (ap.herdr("agent", "list") or {}).get("agents", []):
        sid = (a.get("agent_session") or {}).get("value")
        if a.get("agent") == "claude" and sid and a["pane_id"] not in known:
            if a.get("agent_status") in ("working", "unknown") and (a.get("state_labels") or {}).get("working"):
                a["agent_status"] = "idle"  # 起動待ち。pane_sessions() と同じ
            if a.get("agent_status") == "blocked" and (a.get("state_labels") or {}).get("done", "").startswith("🙋") \
                    and not dialog(ap.sh("herdr", "pane", "read", a["pane_id"], "--source", "visible", "--lines", "60").stdout):
                a["agent_status"] = "idle"  # 文章で質問して終わっただけで、ダイアログは出ていない
            panes.setdefault(sid, a)
    return panes


def codex_panes(ap):
    """session id -> pane。0.180 からは記録を開いているのが共有の daemon なので、フォルダと画面の文字で突き合わせる。1 つに決まらなければ触らない。"""
    panes = [a for a in (ap.herdr("agent", "list") or {}).get("agents", []) if a.get("agent") == "codex"]
    files = {m[2]: m[1] for m in re.finditer(r"(/\S*/rollout-\S*-([0-9a-f-]{36})\.jsonl)", ap.sh("lsof", "-c", "codex").stdout)} if panes else {}
    real, squash = lambda p: os.path.realpath(p or "/nonexistent"), lambda x: re.sub(r"[\W_]+", "", x)
    cwd, last = {}, {}
    for sid, f in files.items():
        with open(f, errors="replace") as h:
            m = re.search(r'"cwd":"([^"]+)"', h.readline())
        cwd[sid] = real(m and m[1])
        last[sid] = squash(next((x for t, k, x in reversed(list(codex_rows(f))) if k == "assistant"), ""))[-40:]
    res, twice = {}, set()
    for a in panes:
        near = [s for s in files if cwd[s] in (real(a.get("cwd")), real(a.get("foreground_cwd")))]
        text = squash(ap.sh("herdr", "pane", "read", a["pane_id"], "--source", "recent", "--lines", "200").stdout)
        hit = [s for s in near if last[s] and last[s] in text]
        if len(hit) == 1:
            twice |= {hit[0]} & set(res)
            res[hit[0]] = a
    return {s: a for s, a in res.items() if s not in twice}


def draft(ap, st, pane):
    """いま打ってはいけない: 入力欄に書きかけの文字がある、入力欄が見えない、まだ動いている。"""
    if st.get("kind") != "codex":
        # herdr の状態は、規則を読み直した直後などに一瞬 done になる。送る前に画面でも確かめる
        rows = [l for l in ap.sh("herdr", "pane", "read", pane, "--source", "visible", "--lines", "60").stdout.splitlines() if l.strip()][-12:]
        return bool(re.search(r"⏵.*esc to interrupt|Waiting for \d+ background agent", "\n".join(rows))) or ap.prompt_text(pane) != ""
    lines = ap.sh("herdr", "pane", "read", pane, "--source", "visible", "--lines", "60", "--format", "ansi").stdout.splitlines()
    at = [l for l in lines if ap.ANSI.sub("", l).lstrip().startswith("›")]
    return not at or ap.ANSI.sub("", re.sub(r"\x1b\[2m.*?(\x1b\[0m|\x1b\[22m|$)", "", at[-1])).strip() != "›"  # 薄い文字は空欄のヒント


def hit_by_disk(ap, sid, st, pane, since):
    """満杯のせいで止まったか。since 以降の記録か画面に満杯のエラーがある、または次に起きる予定が無い。"""
    if st.get("quiet") in ("esc", "limit"):
        return False  # 人が Esc で止めた / rl_resume.py の担当
    if not (st.get("nudge_at") or st.get("quiet")) or DISK.search(ap.sh("herdr", "pane", "read", pane, "--source", "visible", "--lines", "60").stdout):
        return True
    for f in glob.glob(f"{HOME}/.claude/projects/*/{sid}.jsonl"):
        if os.path.getmtime(f) >= since:
            with open(f, "rb") as h:
                h.seek(max(0, os.path.getsize(f) - 300_000))
                for l in h.read().decode("utf-8", "replace").splitlines():
                    t = re.search(r'"timestamp":"([^"]{19})', l)
                    if t and DISK.search(l) and t[1] >= time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since)):
                        return True
    return False


def entries(sid):
    """transcript の終わりのほう (4 MB) にある user の行の (時刻, dict)。"""
    for f in glob.glob(f"{HOME}/.claude/projects/*/{sid}.jsonl"):
        with open(f, "rb") as h:
            h.seek(max(0, os.path.getsize(f) - 4_000_000))
            for l in h.read().decode("utf-8", "replace").splitlines():
                if '"type":"user"' not in l:
                    continue
                try:
                    d = json.loads(l)
                    yield calendar.timegm(time.strptime(d["timestamp"][:19], "%Y-%m-%dT%H:%M:%S")), d
                except (ValueError, KeyError, TypeError):
                    pass  # 切れた行、時刻の無い行


def content(d):
    c = (d.get("message") or {}).get("content") if d.get("type") == "user" and not d.get("isSidechain") else None
    return [{"type": "text", "text": c}] if isinstance(c, str) else [x for x in c or [] if isinstance(x, dict)]


def codex_rows(f):
    """Codex の記録の終わりのほうの (時刻, "user" か "assistant" か "output", 文字列)。"""
    with open(f, "rb") as h:
        h.seek(max(0, os.path.getsize(f) - 4_000_000))
        for l in h.read().decode("utf-8", "replace").splitlines():
            try:
                d = json.loads(l)
                q = d["payload"]
                t = calendar.timegm(time.strptime(d["timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, KeyError, TypeError):
                continue
            if d.get("type") != "response_item":
                continue
            if q.get("type") == "message" and q.get("role") in ("user", "assistant"):
                yield t, q["role"], "\n".join(x.get("text", "") for x in q.get("content") or [] if isinstance(x, dict))
            elif q.get("type") in ("function_call_output", "custom_tool_call_output"):
                yield t, "output", json.dumps(q.get("output"))


def disk_error_at(sid, codex=False):
    """道具が満杯で失敗した最後の時刻。そのあと Bash が動いていれば 0（もう立ち直っている）。会話に「満杯」と出ただけのものは数えない。"""
    at = 0
    if codex:  # 失敗の印が無いので、最後の道具の出力だけを見る
        for f in glob.glob(f"{HOME}/.codex/sessions/*/*/*/rollout-*-{sid}.jsonl"):
            for t, kind, text in codex_rows(f):
                if kind == "output":
                    at = t if re.search("ENOSPC|No space left on device", text) else 0
        return at
    for t, d in entries(sid):
        for x in content(d):
            if x.get("type") != "tool_result":
                continue
            if x.get("is_error") and DISK_ERR.search(json.dumps(x.get("content"))[:600]):
                at = t
            elif not x.get("is_error") and isinstance(d.get("toolUseResult"), dict) and "stdout" in d["toolUseResult"]:
                at = 0
    return at


def arm_missed(ap, since):
    """満杯の間に打たれた /loop や autopilot off は state に書けなかった。空いたので反映する。"""
    def apply(sid, said, kind, cwd):
        said = [(t, intent(x), x) for t, x in said if t >= since and not x.lstrip().startswith(("<", TAG, "[balance]", "# AGENTS.md", "This session is being continued"))]
        said = [x for x in said if x[1]]
        st = load(sid)
        if not said or (said[-1][1] == "on") == bool(st.get("armed")) or (os.path.exists(path(sid)) and os.path.getmtime(path(sid)) > said[-1][0]) \
                or (st.get("off") and said[-1][2].strip() == (st.get("wake") or "").strip()):
            return  # 今の state と同じか、そのあとに書けている
        on = said[-1][1] == "on"
        if save(sid, {"armed": True, "kind": kind, "cwd": cwd, "blocks": 0, "nudges": 0, "disk": time.time()} if on else {"off": True, "wake": st.get("wake")}):
            log(f"{sid[:8]} {said[-1][1]}: sent while the disk was full")

    for sid, d in claude_panes(ap).items():
        apply(sid, [(t, x["text"]) for t, e in entries(sid) if not e.get("isMeta") for x in content(e) if x.get("type") == "text"], "claude", d.get("cwd"))
    for sid in codex_panes(ap):
        for f in glob.glob(f"{HOME}/.codex/sessions/*/*/*/rollout-*-{sid}.jsonl"):
            m = re.search(r'"cwd":"([^"]+)"', open(f, errors="replace").readline())
            apply(sid, [(t, x) for t, kind, x in codex_rows(f) if kind == "user"], "codex", m and m[1])


def mark(since):
    """自律モードの全部に「満杯で止まったかもしれない」と印を付ける。続けさせるのは tick（できるまで毎分やり直す）。"""
    for f in glob.glob(f"{DIR}/*.json"):
        if load(os.path.basename(f)[:-5]).get("armed"):
            patch(os.path.basename(f)[:-5], disk=since)


def wait_for_disk(ap):
    """満杯の間はここで待つ（書けないので、覚えておく場所はメモリだけ）。launchd は前の tick が終わるまで次を起動しない。"""
    since, ok = time.time() - 300, 0  # 気づく前に止まったものも含める
    notify(f"ディスクの空きが {free_gb():.1f} GB。空いたら、止まったセッションを自動で続ける")
    while ok < 20 and free_gb() < ROOM:
        ok = ok + 1 if free_gb() >= FULL else 0
        time.sleep(15)
    log(f"disk was full since {time.strftime('%H:%M', time.localtime(since))}, {free_gb():.1f} GB free now")
    mark(since)
    time.sleep(10)
    try:
        arm_missed(ap, since)
    except Exception as e:  # 満杯で切れた記録があっても、再開は止めない
        log(f"arm_missed: {type(e).__name__}: {e}")
    notify("ディスクが空いた。止まったセッションを続けさせる")


def tick(dry):
    import acct_pick as ap
    if free_gb() < FULL and not dry:
        wait_for_disk(ap)
    now = time.time()
    for sid, st, a in armed_panes(ap):
        pane, status = a["pane_id"], a.get("agent_status")
        if status == "blocked":
            screen = ap.sh("herdr", "pane", "read", pane, "--source", "visible", "--lines", "60").stdout
            menu = dialog(screen)
            h = hashlib.sha1((menu or screen).encode()).hexdigest()
            if st.get("menu") != h:  # 2 回続けて同じ画面のときだけ動く（人が答えている最中や hook の処理中に割り込まない）
                if not dry:
                    patch(sid, menu=h, told=False)
            elif not st.get("told") and (dry or patch(sid, told=True)):
                if menu and not RISKY_CMD.search(re.sub(r"^[ │]+", "", screen, flags=re.M)) and not RISKY_ASK.search(screen) \
                        and "limit to reset" not in screen:
                    log(f"{'[dry] ' if dry else ''}{sid[:8]} pane {pane}: Enter on {menu[:80]!r}")
                    if not dry:
                        ap.sh("herdr", "pane", "send-keys", pane, "Enter")
                else:
                    log(f"{sid[:8]} pane {pane}: needs a person")
                    if not dry:
                        notify(f"{pane} のダイアログは自動で答えられない")
            continue
        if st.get("menu") and not dry:  # ダイアログが消えた。同じものがまた出たら、また答える
            patch(sid, menu=None)
        # ディスク満杯で止まった。送れるまで毎回やり直す。満杯と空きを繰り返しても 10 分に 1 回まで
        if status in ("idle", "done") and st.get("quiet") not in ("esc", "limit") and now > st.get("disk_done", 0) + 600 and free_gb() >= FULL:
            err = disk_error_at(sid, st.get("kind") == "codex") > max(st.get("disk_done", 0), now - 86400)
            if err or st.get("disk") and hit_by_disk(ap, sid, st, pane, st["disk"]):
                if draft(ap, st, pane):
                    continue
                log(f"{'[dry] ' if dry else ''}{sid[:8]} pane {pane}: resume after full disk")
                if not dry and patch(sid, nudge_at=now + 900, disk=None, disk_done=now):
                    ap.sh("herdr", "pane", "run", pane, f"{TAG} The disk was full and has space again ({free_gb():.0f} GB free). Continue where you left off. First "
                          f"check that files written around then are not empty or cut off, and keep your own disk use on this Mac low. {finish(sid)}")
                    time.sleep(3)  # 一斉に動かさない
                continue
            if st.get("disk") and not dry:
                patch(sid, disk=None)
        if status in ("idle", "done") and "quiet" in st and not (st["quiet"] or st.get("nudge_at")) and not dry:
            patch(sid, nudge_at=now + 900)  # Stop を記録できなかった。15 分たっても動かなければ起こす
            continue
        if status in ("idle", "done") and st.get("nudge_at") and now >= st["nudge_at"]:
            if draft(ap, st, pane):
                continue  # 書きかけの文字がある
            if load(sid).get("nudge_at") != st["nudge_at"]:
                continue  # その間に動いた、または off になった
            if st.get("nudges", 0) >= MAX_NUDGES:
                log(f"{sid[:8]} off: {MAX_NUDGES} nudges without progress")
                if not dry:
                    save(sid, {})
                    notify(f"{pane} は {MAX_NUDGES} 回起こしても進まないのでやめた")
                continue
            n = st.get("nudges", 0) + 1
            log(f"{'[dry] ' if dry else ''}{sid[:8]} pane {pane}: nudge {n}")
            if not dry and patch(sid, nudge_at=None, nudges=n):
                ap.sh("herdr", "pane", "run", pane, f"{TAG} continue. {finish(sid)}")


def selftest():
    import tempfile
    global DIR, notify, free_gb
    DIR, notify, free_gb = tempfile.mkdtemp(), lambda m: None, lambda: 50
    H = lambda ev, sid="s", codex=False, **k: handle({"session_id": sid, "hook_event_name": ev, "cwd": "/x", **k}, codex, now=1000)
    q = lambda label, text="Which?": {"questions": [{"question": text, "options": [{"label": label, "description": ""}, {"label": "B"}]}]}
    # 自律モードでなければ何も変えない
    assert H("UserPromptSubmit", prompt="fix the loop bug") is None
    assert H("PreToolUse", tool_name="AskUserQuestion", tool_input=q("A")) is None
    assert H("PermissionRequest", tool_name="Bash", tool_input={"command": "gh pr create"}) is None and H("Stop") is None
    assert H("UserPromptSubmit", prompt="<task-notification>work independently") is None
    # 始める・終える言い方（実際のプロンプトから）
    for t, w in {"keep working on it for the next 12 hours /loop": "on", "/double-check /loop 4 hours go": "on", "use $loop on this": "on",
                 "[$loop](/a/loop/SKILL.md) do it": "on", "/x/shared:overnight finish": "on", "/loop fix X": "on", "autopilot on": "on",
                 "go ahead. work independently for the rest of today": "on", "keep working for the next 8 hours independetly": "on",
                 "stop the current loop. your job now is to /loop work": "on", "/goal ship it": "on",
                 "autopilot off.": "off", "turn autopilot off": "off", "cancel the deploy check loop": "off", "/goal clear": "off",
                 "what's /overnight, is it better than /loop?": None, "it starts with /loop, /goal, phrases like \"work independently\"": None,
                 "make the two modules work independently": None, "do not work autonomously, ask me": None, "/loop-status": None,
                 "see src/loop and ~/x/loop.py": None, "ロボットが自律的に動く仕組み": None, "try each fix independently": None,
                 "<pasted_content id=1>/loop x</pasted_content id=1> summarize": None}.items():
        assert intent(t) == w, (t, intent(t))
    # 入る
    assert "autonomous" in json.dumps(H("UserPromptSubmit", prompt="/loop finish X"))
    r = H("PreToolUse", tool_name="AskUserQuestion", tool_input=q("A"))["hookSpecificOutput"]
    assert r["permissionDecision"] == "allow" and r["updatedInput"]["answers"] == {"Which?": "A"} and r["updatedInput"]["questions"]
    assert H("PreToolUse", tool_name="AskUserQuestion", tool_input=q("Run on 実機"))["hookSpecificOutput"]["permissionDecision"] == "deny"
    P = lambda c, **k: H("PermissionRequest", tool_name="Bash", tool_input={"command": c}, **k)["hookSpecificOutput"]["decision"]
    assert P("cd x && gh pr create --title 'confirm the form'") == {"behavior": "allow"}
    assert [P(c)["behavior"] for c in ("a; rm -rf ~", "git push --force origin x", "git push origin x")] == ["deny", "deny", "allow"]
    plan = {"plan": "p"}
    assert H("PermissionRequest", tool_name="ExitPlanMode", tool_input=plan)["hookSpecificOutput"]["decision"]["updatedInput"] == plan
    # 終わり方
    assert H("Stop", session_crons=[{"recurring": False}]) is None and load("s")["nudge_at"] == 5500
    assert H("Stop", background_tasks=[{"status": "running"}]) is None and load("s")["nudge_at"] == 3700
    assert H("Stop")["decision"] == "block"
    stop = dict(tool_name="ScheduleWakeup", tool_input={"stop": True})
    assert H("PreToolUse", **stop)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert H("PreToolUse", **stop) is None and H("Stop") is None
    # ScheduleWakeup でも入る。上限で抜ける
    H("PreToolUse", sid="t", tool_name="ScheduleWakeup", tool_input={"delaySeconds": 60})
    assert all(H("Stop", sid="t")["decision"] == "block" for _ in range(MAX_BLOCKS)) and H("Stop", sid="t") is None and not load("t")
    # codex、off
    H("UserPromptSubmit", sid="c", codex=True, prompt="$loop do it")
    r = H("Stop", sid="c", codex=True)["reason"]
    assert "blocking command" in r and "off c`" in r
    assert [bool(H("Stop", sid="c", codex=True)) for _ in range(8)] == [True] * 6 + [False, True] and load("c")["nudge_at"]
    H("UserPromptSubmit", sid="c", prompt="autopilot off")
    assert H("Stop", sid="c") is None
    # 人の off は、予約済みの起動や ScheduleWakeup では戻らない。人が入れ直せば戻る
    wk = dict(tool_name="ScheduleWakeup", tool_input={"delaySeconds": 60, "prompt": "/loop go"})
    H("UserPromptSubmit", sid="o", prompt="/loop go"); H("PreToolUse", sid="o", **wk); H("UserPromptSubmit", sid="o", prompt="autopilot off")
    H("UserPromptSubmit", sid="o", prompt="/loop go"); H("PreToolUse", sid="o", **wk)
    assert not load("o").get("armed") and not patch("o", nudges=1) and H("Stop", sid="o") is None
    assert "systemMessage" in H("UserPromptSubmit", sid="o", prompt="keep at it /loop")
    H("Stop", sid="o"); assert load("o")["nudge_at"]
    save("z", {"off": True, "self": True, "wake": "/loop go"}); H("PreToolUse", sid="z", **wk); assert not load("z").get("armed")
    H("UserPromptSubmit", sid="z", prompt="watch the CI"); H("PreToolUse", sid="z", **wk); assert load("z")["armed"]
    H("Interrupt", sid="o"); assert load("o")["nudge_at"] is None
    # ディスクが一杯: 止めさせる（空いたら起こす）。ループは終わらせない。書けなくても例外にしない
    H("UserPromptSubmit", sid="d", prompt="/loop x"); free_gb = lambda: 0.1
    assert H("Stop", sid="d") is None and load("d")["armed"]
    assert "disk is full" in H("PreToolUse", sid="d", **stop)["hookSpecificOutput"]["permissionDecisionReason"] and load("d")["armed"]
    real_arm = arm_missed
    room, naps, real_sleep, time.sleep = [0.1, 0.1, 0.3, 0.9, 1.5], [], time.sleep, lambda n: (naps.append(n), len(room) > 1 and room.pop(0))
    free_gb, globals()["arm_missed"] = lambda: room[0], lambda ap, since: json.loads("cut off")
    wait_for_disk(None)
    assert naps == [15, 15, 15, 15, 10] and load("d")["disk"], naps
    naps.clear(); room[:] = [0.7]; wait_for_disk(None)
    assert len(naps) == 21  # 0.5〜1 GB のまま 5 分
    free_gb, time.sleep = lambda: 50, real_sleep
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    row = lambda **x: (1, {"type": "user", "timestamp": now, "message": {"content": [x]}})
    real_entries = globals()["entries"]
    for want, x in ((1, dict(type="tool_result", is_error=True, content="this computer's disk is full (ENOSPC) on the volume")), (0, dict(type="tool_result", is_error=True, content="euler: No space left on device")), (0, dict(type="text", text="ENOSPC")),
                    (0, dict(type="tool_result", content="grep: ENOSPC"))):
        globals()["entries"] = lambda sid: [row(**x)]
        assert disk_error_at("d") == want, x
    ok = row(type="tool_result", content="hi"); ok[1]["toolUseResult"] = {"stdout": "hi"}
    bad = row(type="tool_result", is_error=True, content="ENOSPC: no space left on device, open")
    globals()["entries"] = lambda sid: [bad, ok]
    assert disk_error_at("d") == 0
    globals()["entries"] = lambda sid: [ok, bad, row(type="tool_result", content="read ok")]
    assert disk_error_at("d") == 1
    class AP:
        live_sessions = staticmethod(lambda: {})
        pane_sessions = staticmethod(lambda ss: {"late": {"pane_id": "p1", "cwd": "/"}})
        herdr = staticmethod(lambda *a: {"agents": [{"agent": "claude", "pane_id": p, "cwd": "/", "agent_session": {"value": v}} for p, v in (("p1", "stale"), ("p2", "chat"))]})
    assert {k: v["pane_id"] for k, v in claude_panes(AP).items()} == {"late": "p1", "chat": "p2"}  # pid が優先。分からない pane だけ herdr の id
    globals()["entries"] = lambda sid: [row(type="text", text="keep going /loop" if sid == "late" else "why is the disk full?")]
    real_arm(AP, 0)
    assert load("late")["armed"] and not load("chat")
    os.utime(path("late"), (0, 0))
    globals()["entries"] = lambda sid: [row(type="text", text="autopilot off")]
    real_arm(AP, 0)
    assert load("late").get("off") and not load("late").get("armed")  # 満杯の間に打った off
    H("UserPromptSubmit", sid="late", prompt="/loop x")
    globals()["entries"] = real_entries
    f = f"{DIR}/rollout.jsonl"
    cx = lambda text: json.dumps({"timestamp": now, "type": "response_item", "payload": {"type": "function_call_output", "output": text}})
    open(f, "w").write(cx("x: No space left on device") + "\n{cut off")
    assert [k for _, k, _ in codex_rows(f)] == ["output"]
    H("Interrupt", sid="late"); assert not hit_by_disk(None, "late", load("late"), "p", 0)
    H("UserPromptSubmit", sid="lim", prompt="/loop x"); H("StopFailure", sid="lim", error="rate_limit"); assert not hit_by_disk(None, "lim", load("lim"), "p", 0)
    good, DIR = DIR, "/dev/null/x"
    assert save("d", {}) is False and "by itself" in H("UserPromptSubmit", sid="d2", prompt="/loop x")["systemMessage"]
    DIR = good
    # アカウントを移すと id が変わる
    old, t = "0" * 8 + "-0000-0000-0000-" + "0" * 12, f"{DIR}/t.jsonl"
    open(t, "w").write('{"forkedFrom":{"sessionId":"%s"}}' % old)
    save(old, {"armed": True, "nudge_at": 5, "blocks": 0})
    assert H("UserPromptSubmit", sid="n", prompt="[balance] moved. ScheduleWakeup({}) without stopping", transcript_path=t) and load("n")["armed"] and not load(old)
    # 使用量制限の間は起こさない。戻ったあとの continue でも自律モードのまま
    H("Stop", sid="n"); H("StopFailure", sid="n", error="rate_limit"); assert load("n")["nudge_at"] is None
    assert "autonomous" in json.dumps(H("UserPromptSubmit", sid="n", prompt="continue")) and H("Stop", sid="n")["decision"] == "block"
    assert dialog("x\n ❯ 1. Yes\n   2. No").strip().startswith("❯ 1. Yes") and dialog("  1. Yes\n❯ 2. No") is None
    print("ok")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "hook":
        try:
            r = handle(json.load(sys.stdin), "--codex" in sys.argv)
            if r:
                print(json.dumps(r, ensure_ascii=False))
        except Exception as e:  # hook の失敗でセッションを壊さない
            log(f"hook error: {type(e).__name__}: {e}")
    elif cmd == "tick":
        tick("--dry" in sys.argv)
    elif cmd in ("on", "off"):
        sid = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
        if not sid:
            sys.exit("session id が分からない。引数で渡す")
        if len(sys.argv) > 2 and cmd == "on":  # 先頭の数文字でもよい
            hits = {re.search(r"([0-9a-f-]{36})\.jsonl$", f)[1] for g in (f"{HOME}/.claude/projects/*/{sid}*.jsonl", f"{HOME}/.codex/sessions/*/*/*/*{sid}*.jsonl")
                    for f in glob.glob(g) if re.search(r"[0-9a-f-]{36}\.jsonl$", f)}
            if len(hits) != 1:
                sys.exit(f"{sid!r} に合うセッションが {len(hits)} 件")
            sid = hits.pop()
        st = load(sid)
        if cmd == "off" and st.get("armed") and free_gb() < FULL:
            sys.exit(f"{TAG} The disk is full. Do not end the loop and do not poll: just end your turn. You are resumed automatically once there is space.")
        if cmd == "off" and st.get("armed") and not st.get("stopcheck"):  # やり残したまま off で抜けるのを 1 回だけ確かめる
            save(sid, {**st, "stopcheck": True})
            sys.exit(f"{CHECK}If so, run the same off command again. Autopilot is still on.")
        kind = "claude" if glob.glob(f"{HOME}/.claude/projects/*/{sid}.jsonl") else "codex"
        save(sid, {"armed": True, "kind": kind, "cwd": os.getcwd()} if cmd == "on" else {"off": True, "wake": st.get("wake"), "self": not st.get("off") or st.get("self", False)})  # 予約済みの起動で戻らないように残す
        log(f"{sid[:8]} {cmd}: command")
        print(f"autopilot {cmd}: {sid[:8]}")
    elif cmd == "resume":
        mins = next((float(a) for a in sys.argv[2:] if a.isdigit()), 60)
        mark(time.time() - 60 * mins)
        tick("--dry" in sys.argv)
    elif cmd == "selftest":
        selftest()
    else:
        for f in sorted(glob.glob(f"{DIR}/*.json"), key=os.path.getmtime):
            st = load(os.path.basename(f)[:-5])
            if st.get("armed"):
                print(os.path.basename(f)[:8], st)
        subprocess.run(["tail", "-15", f"{DIR}/log"])


if __name__ == "__main__":
    main()
