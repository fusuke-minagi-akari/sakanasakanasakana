#!/usr/bin/env bash
# Tells herdr whether a stopped Claude turn is really the end. Hook for Stop, StopFailure, UserPromptSubmit and SessionStart.
#
# herdr reads Claude's state off the screen, so a turn that ends with a wakeup, background task or lab job pending looks
# "done" and jumps to the front of cmd+x 1. On Stop this puts labels on the pane; `line` turns them into the status line
# "✻ waiting: 1 wakeup…", which herdr's own live_turn_working rule reads as "working".
# (`herdr pane report-agent` can't do this: for claude, screen detection wins. Checked on 0.7.1.)
#
# manifest() adds one rule of ours on top: with nothing running (only a wakeup, a usage limit…) the pane is "unknown", which herdr
# draws grey and last in the list. So orange = something is running, grey = will check back by itself, blue = finished, new.
#
# The agent list then shows "💬 msg returned" / "⏳ …" (will continue by itself) or "■ stopped" / "⚠ …" (needs you).
# A turn whose last message asks the user something (see ASK) is shown as "blocked"
# (first in the list), as "🙋 needs you", even with work pending and through later wakeups, until the user has typed a reply.
# The "blocked" label and the fu_asked token (time of the ask) remember it.
# Everything lives in herdr's memory, so a full disk doesn't matter, and herdr itself drops a wait that takes too long
# (--ttl-ms): the session then surfaces as done.
# Scripts must not trust herdr's "working" for a waiting pane: acct_pick.pane_sessions() turns it back into idle for them.
#
# Usage limit: Claude itself or rl_resume.py continues after the reset -> waiting, unless the reset is > 6 h away.
# Moved by /balance, or Claude restarted: wakeups and background tasks died with the old process -> stopped, until the
# next turn ends (/balance's re-arm message starts one). A limit still counts: rl_resume.py continues the new copy too.
# Full disk with nothing pending: autopilot.py resumes its own sessions when space returns -> waiting; others -> "⚠".
# Codex has no wakeups, and a lab job can't wake it, so its "done" is always "stopped"; codex() only adds the label.
#
#   herdr-claude-done.sh            hook, JSON on stdin
#   herdr-claude-done.sh line       print the status line text, or nothing
#   herdr-claude-done.sh selftest
set -uo pipefail
DB=${HERDR_WAIT_DB:-$HOME/.cache/offload/fuq.db}

meta() { herdr pane report-metadata "$@" >/dev/null 2>&1; return 0; }
stopped() { meta "$1" --source fu:state --state-label "done=$2" --state-label "idle=$2"; }   # idle = done and already looked at
clear_wait() { meta "$1" --source fu:wait --clear-state-labels; }
# waiting <seconds until it counts as stuck> <text for the agent list> <text for the status line>
# the "unknown" label carries the status line text; a grey pane (see manifest) also shows it in the agent list, e.g. "1 wakeup"
waiting() { stopped "$HERDR_PANE_ID" "■ stopped"; meta "$HERDR_PANE_ID" --source fu:wait --state-label "working=$2" --state-label "unknown=$3" --ttl-ms $(( $1 * 1000 )); }

# Is a message asking the user for something the work depends on? Not: offers ("if you'd like", "no rush"), things for other people, quoted
# text and code, or a 🙋 in mid-sentence as a mere marker. Tuned 12/30 on 6,700 logged turns: about 6 in 7 of its hits are real.
ASK='def optional: test("\\bif (you|the|one|it|that|any)\\b[^.?]*(your (call|decision)|you(.d| would)? (like|want|prefer))|for later|no rush|not urgent|whenever you|optional|nothing (needs|is waiting on|for you|pending)|if you.d rather|急ぎでは|任意"; "i");
def others: test("reviewer|review from|\\bsomeone\\b|\\bon site\\b|(needs?|for) (a|another) person|needed from people|real[- ](robot|arm)|before using|^[^a-z]*for later|you can ignore|I.ll tell you when"; "i");
def ask: gsub("(?s)```.*?(```|$)"; "") | split("\n") | map(select(test("\\S") and (test("^\\s*>") | not)))
  | any(.[]; test("^[\\s*#>|0-9.-]*🙋|🙋[\\s*]*(please|paste|run|open|reply|copy|connect|choose|pick|confirm|approve)\\b"; "i") and (optional | not) and (others | not))
  or (.[-6:] | any(.[]; (optional | not) and (
    test("[?？][\"”」）)*_`]*\\s*$|\\*\\*[^*]*[?？][\"”」）]*\\*\\*")
    or test("\\b(shall|should|can|may) I\\b[^.?]*\\?|\\b(want me to|do you want)\\b[^.?]*\\?|(need|waiting (for|on)) (you\\b(?! to know)|your (\\w+ )?(answer|ok\\b|go\\b|go-ahead|decision|reply|approval|call|token|input|confirmation|yes))"; "i")
    or test("(ますか|ですか|でしょうか|(教えて|決めて|返事を|選んで)(ください|お願い))"))));
'

asked() { meta "$HERDR_PANE_ID" --source fu:ask --state-label "blocked=$1" --token "fu_asked=$2"; }
clear_ask() { meta "$HERDR_PANE_ID" --source fu:ask --clear-state-labels --clear-token fu_asked; }
# answered <time of the ask> <transcript>: the user has typed something since. Wakeups, task results and what our scripts type don't count
open_ask() { herdr pane get "$HERDR_PANE_ID" 2>/dev/null | jq -r '.result.pane | [.state_labels.blocked // "■ stopped", .tokens.fu_asked // "-"] | @tsv' 2>/dev/null; }
answered() {
  local t
  t=$(grep -a '"origin":{"kind":"human"' "$2" 2>/dev/null | grep -av -e '\[autopilot\] ' -e '\[balance\] ' | tail -1 | jq -r '.timestamp | sub("\\.[0-9]+Z$"; "Z") | fromdate' 2>/dev/null)
  [[ $t =~ ^[0-9]+$ ]] && (( t >= $1 ))
}

line() {
  local text pane
  pane=$(herdr pane get "$HERDR_PANE_ID" 2>/dev/null)
  text=$(jq -r '.result.pane.state_labels // {} | select(.working) | .unknown // "work pending"' 2>/dev/null <<<"$pane")
  # nothing wakes Claude when a detached codex ends, so look here, at every redraw
  if [[ $text == *"background codex"* ]] && ! detached; then
    text=${text#*background codex}; text=${text#, }
    if [ -n "$text" ]; then waiting 4800 "💬 msg returned" "$text"; else clear_wait "$HERDR_PANE_ID"; fi
  fi
  if [ -n "$text" ]; then printf '✻ waiting: %s…' "$text"   # the "…" must stay last: herdr matches on it
  else jq -j '.result.pane.state_labels.done // "" | select(startswith("🙋"))' 2>/dev/null <<<"$pane"; fi   # read by the fu_ask rule
}

at() { date -d "@$1" "$2" 2>/dev/null || date -r "$1" "$2"; }   # epoch to text: GNU, then macOS
full() { (( $(df -k "${AUTOPILOT_DISK:-$HOME}" | awk 'END{print $4}') < 500000 )); }   # same limit as FULL in autopilot.py
armed() { [ "$(jq -r '.armed // false' "$HOME/.claude/cache/autopilot/$1.json" 2>/dev/null)" = true ]; }

# limited <transcript>: the conversation ends in a usage limit / overload that will be continued automatically
limited() {
  local reset now when; now=$(date +%s)
  reset=$(python3 -B -c '
import os, sys
sys.path.insert(0, os.path.expanduser("~/.claude/scripts"))
import rl_resume as r
s = r.claude_stuck(sys.argv[1])
if s:
    skip = open(r.SKIP_FILE).read().split() if os.path.exists(r.SKIP_FILE) else []
    given_up = r.jload(r.STATE, {}).get(s["id"], {}).get("tries", 0) >= r.MAX_TRIES
    if not (given_up or s["id"] in skip or any(r.under(s["cwd"], c[4:]) for c in skip if c.startswith("cwd:"))):
        print(int(s["reset"] or s["at"] + 900))' "$1" 2>/dev/null)
  [[ $reset =~ ^[0-9]+$ ]] || return 1
  if (( reset - now > 21600 )); then stopped "$HERDR_PANE_ID" "⚠ limit until $(at "$reset" '+%m/%d %H:%M')"; return 0; fi
  (( reset < now )) && reset=$now
  when=$(at "$reset" +%H:%M)
  # rl_resume types "continue" 5 min after the reset and retries every 30 min: past 45 min, something is wrong
  waiting $(( reset - now + 2700 )) "⏳ limit until $when" "limit, resumes after $when"
}

# herdr's own Claude rules plus fu_waiting, fu_ask and fu_dialog. A local file replaces the downloaded one, so it is rebuilt whenever that one is updated.
manifest() {
  local r=${XDG_STATE_HOME:-$HOME/.local/state}/herdr/agent-detection/remote/claude.toml l=${XDG_CONFIG_HOME:-$HOME/.config}/herdr/agent-detection/claude.toml
  [ -s "$r" ] || return 0
  [ "$l" -nt "$r" ] && [ "$l" -nt "$0" ] && return 0
  mkdir -p "${l%/*}" 2>/dev/null
  if { { cat "$r" && cat <<'RULE'

# added by ~/.claude/hooks/herdr-claude-done.sh, which also rebuilds this file: edit there
[[rules]]
id = "fu_waiting"
state = "unknown"
priority = 972
region = "bottom_non_empty_lines(12)"
line_regex = ['^\s*✻ waiting: .*…\s*$']
not = [
  { contains = ["esc to interrupt"] },
  { line_regex = ['✻ waiting: .*(background|lab job)'] },
  { line_regex = ['Waiting for [1-9]\d* background agents? to finish'] },
  { line_regex = ['…\s+\(\d+[smh](?:\s|·)'] },
]

# An ask comes first even while subagents run: they keep the title spinner going, which osc_title_working (1100) reads as working
[[rules]]
id = "fu_ask"
state = "blocked"
priority = 1110
visible_blocker = true
region = "bottom_non_empty_lines(20)"
line_regex = ['^\s*🙋 needs you']
not = [
  { contains = ["esc to interrupt"] },
  { contains = ["esc to cancel"] },
  { line_regex = ['…\s+\(\d+[smh](?:\s|·)'] },
]

# An open dialog, by its footer. herdr looks below the last horizontal rule, but a named session draws its name on one under the dialog,
# and the rule for named sessions expects another order of hints (12/30: a question and a permission prompt hidden for 20-50 min).
[[rules]]
id = "fu_dialog"
state = "blocked"
priority = 1120
region = "bottom_non_empty_lines(5)"
visible_blocker = true
contains = ["esc to cancel"]
any = [
  { contains = ["enter to select"] },
  { contains = ["enter to confirm"] },
  { contains = ["tab to amend"] },
]
RULE
  } >"$l.$$"; } 2>/dev/null; then
    mv "$l.$$" "$l" && { herdr server reload-agent-manifests >/dev/null 2>&1 || rm -f "$l"; }   # no reload: build it again at the next Stop
  else rm -f "$l.$$"; fi   # full disk: keep the old one
  return 0
}

# Background shells of this Claude that have run for over 12 h, or whose only commands are grep and the like, each running for over 1 h
# (12/29: a finished session stayed orange behind a grep that waited 8 h for input): hung, or forgotten. They must not hide a finished session:
# every turn would renew the 4 h limit (12/25: two sessions with shells hung for 1.5 and 3 days).
old_shells() {
  ps -axww -o pid=,ppid=,etime=,command= | awk -v p="${CLAUDE_PID:-$PPID}" '
    $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ { up[$1] = $2; n = split($3, a, ":"); h[$1] = $3 ~ /-/ ? 99 : (n == 3 ? a[1] + 0 : 0); snap[$1] = /shell-snapshots/; c = $4; sub(/.*\//, "", c); cmd[$1] = c }
    END {
      for (i in up) if (!snap[i]) { for (j = i; (j in up) && up[j] != p; j = up[j]) if (up[j] == j) break
        if (j in up && up[j] == p && j != i) { if (h[i] >= 1 && cmd[i] ~ /^(grep|ugrep|rg|head|wc|sort|sed|awk|_)$/) idle[j] = 1; else busy[j] = 1 } }
      for (i in up) if (up[i] == p && snap[i] && (h[i] >= 12 || (h[i] >= 1 && idle[i] && !busy[i]))) k++
      print k + 0 }'
}

# A detached (nohup) codex job started from this pane is still running, for under 12 h. Claude doesn't list those as tasks.
detached() {
  ps -axEww -o etime=,command= 2>/dev/null | awk -v p=" HERDR_PANE_ID=$HERDR_PANE_ID " 'index($0 " ", p) && / exec / && $2 ~ /codex$/ { n = split($1, a, ":"); if ($1 !~ /-/ && !(n == 3 && a[1] >= 12)) f = 1 } END { exit !f }'
}

# ponytail: runs on every Claude Stop instead of from a Codex hook, which would need approving in /hooks on each change
codex() {
  local p
  for p in $(herdr agent list 2>/dev/null | jq -r '.result.agents[] | select(.agent == "codex" and (.state_labels.done == null or .state_labels.working != null)) | .pane_id' 2>/dev/null); do
    clear_wait "$p"; stopped "$p" "■ stopped"
  done
}

hook() {
  local in ev sid bg sh cron once err src tr ask jobs=0 text="" cap=14400
  in=$(cat)
  IFS=$'\t' read -r ev sid bg sh cron once err src tr ask < <(printf '%s' "$in" | jq -r "$ASK"'[.hook_event_name, .session_id,
    ([.background_tasks[]? | select(.status == null or .status == "running" or .status == "pending")] | length, (map(select(.type == "shell")) | length)),
    (.session_crons // [] | length), ([.session_crons[]? | select(.recurring != true)] | length),
    (.error // "-"), (.source // "-"), (.transcript_path // "-"),
    (.last_assistant_message // "" | if ask then 1 else 0 end)] | @tsv') || return 0
  [[ $sid =~ ^[A-Za-z0-9_-]+$ ]] || return 0
  [ "$ev" = SessionStart ] && [ "$src" = compact ] && return 0   # same process, everything it waits for is still there
  [ "$ev" = Stop ] || clear_wait "$HERDR_PANE_ID"
  case "$ev" in
    Stop) ;;
    StopFailure)
      case "$err" in rate_limit|server_error|overloaded*) limited "$tr" && return 0 ;; esac
      if [ "$err" = server_error ] && armed "$sid"; then waiting 2700 "⏳ API error, retrying" "API error, retrying"   # autopilot.py: after 10 min
      else stopped "$HERDR_PANE_ID" "⚠ stopped (error)"; fi
      return 0 ;;
    SessionStart)
      if [ "$src" != resume ]; then clear_ask; meta "$HERDR_PANE_ID" --source fu:state --clear-state-labels
      else limited "$tr" || { err=$(open_ask); stopped "$HERDR_PANE_ID" "${err%%$'\t'*}"; }; fi
      return 0 ;;
    *) stopped "$HERDR_PANE_ID" "■ stopped"; return 0 ;;   # new turn
  esac

  codex; manifest
  [ -f "$DB" ] && jobs=$(sqlite3 -readonly -cmd ".timeout 1000" "$DB" "select (select count(*) from jobs where session='$sid' and status in ('queued','staging','running'))
    + (select count(*) from launches where session='$sid' and detached=1 and status='started' and t > strftime('%s','now') - 604800)" 2>/dev/null)
  if (( sh )); then
    local old; old=$(old_shells); (( bg -= old < sh ? old : sh ))
  fi
  if (( bg )); then text+=", $bg background"; elif detached; then text+=", background codex"; fi
  (( ${jobs:-0} )) && text+=", $jobs lab job"   # before the wakeup: a narrow pane cuts off the end
  (( cron )) && text+=", $cron wakeup"
  local since; since=$(open_ask); since=${since##*$'\t'}
  if [ -z "$text" ] && armed "$sid"; then ask=0; clear_ask   # autopilot.py blocks this Stop and has Claude decide by itself
  elif [ "$ask" = 1 ]; then since=$(date +%s)
  elif [[ $since =~ ^[0-9]+$ ]]; then if answered "$since" "$tr"; then clear_ask; else ask=1; fi; fi
  if [ "$ask" = 1 ]; then
    asked "🙋 needs you$text" "$since"; clear_wait "$HERDR_PANE_ID"; stopped "$HERDR_PANE_ID" "🙋 needs you$text"
    return 0
  elif [ -n "$text" ]; then
    # ponytail: fixed limits. ScheduleWakeup fires within 1 h -> 80 min (autopilot.py nudges at 75); everything else 4 h
    # (about when fuq wait-notice gives up). Parse the cron schedule if 4 h proves wrong.
    (( once )) && cap=4800
    waiting "$cap" "💬 msg returned" "${text#, }"
  elif full && armed "$sid"; then waiting 14400 "⏳ disk full" "disk full, resumes when there is space"
  else
    clear_wait "$HERDR_PANE_ID"
    if full; then stopped "$HERDR_PANE_ID" "⚠ stopped (disk full)"; else stopped "$HERDR_PANE_ID" "■ stopped"; fi
    armed "$sid" && return 0   # autopilot.py makes it continue: not done
    herdr notification show "Claude done" --body "$(basename "$PWD") finished" --position bottom-right --sound "done" >/dev/null 2>&1
    return 0
  fi
  sleep 1   # keep the turn open until the status line redraws, else herdr sees "done" for a moment
}

selftest() {
  local t me; t=$(mktemp -d); me=$(cd "$(dirname "$0")" && pwd)/$(basename "$0"); mkdir "$t/bin"
  # stand-in for herdr: one file of label=text lines per pane and source
  cat >"$t/bin/herdr" <<'STUB'
#!/usr/bin/env bash
cd "$T"
case "$1 $2" in
  "pane report-metadata") f=$3.$5; shift 5; : >"$f"
    while [ $# -gt 0 ]; do case $1 in --state-label) printf '%s\n' "$2" >>"$f"; shift 2 ;; --token) echo "${2#*=}" >asked; shift 2 ;; --clear-token) : >asked; shift 2 ;; --ttl-ms) echo $(( $2 / 1000 )) >ttl; shift 2 ;; *) shift ;; esac; done ;;
  "pane get") cat "$3".* 2>/dev/null | jq -Rn --arg a "$(cat asked 2>/dev/null)" '{result:{pane:{tokens:(if $a == "" then {} else {fu_asked:$a} end),state_labels:([inputs|capture("(?<key>[^=]+)=(?<value>.*)")]|from_entries)}}}' ;;
  "agent list") echo '{"result":{"agents":[{"agent":"codex","pane_id":"cx","state_labels":{"working":"old"}},{"agent":"claude","pane_id":"other"}]}}' ;;
  "notification show") echo x >>banner ;;
esac
STUB
  printf '#!/bin/sh\n' >"$t/bin/sleep"; chmod +x "$t/bin/"*
  unset XDG_CONFIG_HOME XDG_STATE_HOME
  export T=$t PATH=$t/bin:$PATH HERDR_WAIT_DB=$t/q.db HERDR_ENV=1 HERDR_PANE_ID=p HOME=$t CLAUDE_CODE_ENTRYPOINT=cli
  mkdir -p "$t/.claude/cache/autopilot"; ln -s "$(cd "$(dirname "$me")/../scripts" && pwd)" "$t/.claude/scripts"
  echo '{"armed":true}' >"$t/.claude/cache/autopilot/auto.json"
  sqlite3 "$t/q.db" "create table jobs(session,status); create table launches(session,detached,status,t); insert into jobs values('j','queued'),('j','done');"
  # is <what> <waiting text> <done label>, after: ev <event> <session> [more JSON]
  ev() { printf '{"hook_event_name":"%s","session_id":"%s"%s}' "$1" "$2" "${3:+,$3}" | bash "$me" || { echo "FAIL exit code of $1"; exit 1; }; }
  is() {
    local l d; l=$(bash "$me" line); d=$(herdr pane get p | jq -r '.result.pane.state_labels.done // ""')
    local want="${2:+✻ waiting: $2…}"; [[ $3 != 🙋* ]] || want=$3
    [ "$l" = "$want" ] && [ "$d" = "$3" ] || { echo "FAIL $1: line '$l', done label '$d'"; exit 1; }
  }
  local B='"background_tasks":[{"status":"running"},{"status":"completed"}]' C='"session_crons":[{"recurring":false}]' S='■ stopped'
  ev Stop a "$B,$C"; is pending '1 background, 1 wakeup' "$S"; [ "$(cat "$t/ttl")" = 4800 ] || { echo "FAIL wakeup limit"; exit 1; }
  ev SessionStart a '"source":"compact"'; is 'compaction keeps it' '1 background, 1 wakeup' "$S"
  CLAUDE_CODE_ENTRYPOINT=sdk-cli ev Stop child; is 'claude -p inside the pane changes nothing' '1 background, 1 wakeup' "$S"
  ev UserPromptSubmit a; is 'new turn' '' "$S"
  ev Stop a "$B"; ev StopFailure a '"error":"unknown"'; is 'API error' '' '⚠ stopped (error)'
  ev Stop a "$B"; [ ! -e "$t/banner" ] || { echo "FAIL banner while waiting"; exit 1; }
  ev Stop a; is finished '' "$S"; [ -e "$t/banner" ] || { echo "FAIL no banner"; exit 1; }
  local Q='🙋 needs you, 1 background, 1 wakeup'
  msg() { ev Stop "${3:-a}" "${2-$B,$C,}\"transcript_path\":\"$t/ask\",\"last_assistant_message\":\"$1\""; }
  # said <seconds from now> <origin> <text>: what the transcript records for a prompt
  said() { printf '{"type":"user","origin":{"kind":"%s"},"message":{"content":"%s"},"timestamp":"%s.123Z"}\n' "$2" "$3" "$(at $(( $(date -u +%s) + $1 )) +%s | jq -r 'todate | rtrimstr("Z")')" >>"$t/ask"; ev UserPromptSubmit a; }
  said -60 human 'do it'
  msg 'x\n🙋 **You:** merge it\n\n日本語。'; is 'ask with work pending' '' "$Q"
  said 5 task-notification x; msg 'No change.'; is 'ask survives a wakeup' '' "$Q"
  said 5 human '[balance] This window was just restarted'; msg 'Re-armed.'; is 'ask survives /balance' '' "$Q"
  ev SessionStart a '"source":"resume"'; is 'ask is back right after a restart' '' "$Q"
  said 5 human 'yes'; msg 'Why? Because.\nok'; is 'ask was answered' '1 background, 1 wakeup' "$S"
  msg 'Done. **Merge it?**'; is question '' "$Q"; clear_ask
  msg '**Still need your answer:** delete it or not.'; is 'ask without a question mark' '' "$Q"; clear_ask
  msg 'The handover waits. 🙋 Paste the token there.'; is 'mid-line 🙋 with a request' '' "$Q"; clear_ask
  local m; for m in '🙋 If the retrain should jump the queue, that is your decision.' 'Late.\n🙋 **Still open, no rush:** captions?' '## 🙋 You — nothing pending' \
    'It is up to date. 🙋 It still needs one reviewer to approve.' 'To nudge them:\n```\n確認お願いできますか 🙏\n```' '> 消せない？' 'Tell 20niship, or tell me to handle it.' \
    'Say **\"send DM\"** whenever you are ready.' '🙋 **Before using the real arm:** measure it.'; do
    msg "$m"; is "not an ask: $m" '1 background, 1 wakeup' "$S"
  done
  msg '進めてよいですか。'; is 'ask in Japanese' '' "$Q"; clear_ask
  msg 'Shall I start?' '' auto; is 'autopilot answers it' '' "$S"
  msg 'ok' "$B,$C," auto; is 'and it does not come back' '1 background, 1 wakeup' "$S"
  msg 'Shall I start?' "$B,$C," auto; is 'autonomous, but work pending' '' "$Q"; clear_ask
  ev Stop j; is 'lab job' '1 lab job' "$S"; [ "$(cat "$t/ttl")" = 14400 ] || { echo "FAIL job limit"; exit 1; }
  printf '#!/bin/sh\necho "1 77 03-05:06:47 zsh /x/shell-snapshots/y"; echo "2 77 11:59:00 zsh /x/shell-snapshots/y"; echo "5 2 11:59:00 sleep 60"; echo "6 2 11:59:00 grep x"; echo "3 78 13:00:00 zsh /x/shell-snapshots/y"\n' >"$t/bin/ps"; chmod +x "$t/bin/ps"
  export CLAUDE_PID=77
  ev Stop a '"background_tasks":[{"status":"running","type":"shell"}]'; is 'only a hung shell' '' "$S"
  ev Stop a '"background_tasks":[{"status":"running","type":"shell"},{"status":"running","type":"shell"},{"status":"running","type":"subagent"}]'; is 'hung shell does not count' '2 background' "$S"
  printf '#!/bin/sh\necho "1 77 08:40:50 zsh /x/shell-snapshots/y"; echo "2 1 08:40:50 zsh /x/shell-snapshots/y"; echo "3 2 08:40:46 /usr/bin/grep -rn x"; echo "4 1 08:40:49 head"\n' >"$t/bin/ps"
  ev Stop a '"background_tasks":[{"status":"running","type":"shell"}]'; is 'grep hung for 8 h' '' "$S"
  printf '#!/bin/sh\necho "1 77 08:40:50 zsh /x/shell-snapshots/y"; echo "3 1 00:02 grep x"\n' >"$t/bin/ps"
  ev Stop a '"background_tasks":[{"status":"running","type":"shell"}]'; is 'poll loop caught in its grep' '1 background' "$S"
  printf '#!/bin/sh\necho "07:21:00 /x/bin/codex exec hi HERDR_PANE_ID=p A=1"\n' >"$t/bin/ps"
  cp "$t/bin/ps" "$t/ps1"
  ev Stop a "$C"; is 'detached codex' 'background codex, 1 wakeup' "$S"
  printf '#!/bin/sh\necho "07:21:00 /x/bin/codex exec hi HERDR_PANE_ID=p2 A=1"\n' >"$t/bin/ps"; is 'it ended, wakeup left' '1 wakeup' "$S"
  cp "$t/ps1" "$t/bin/ps"; ev Stop a; is 'only a detached codex' 'background codex' "$S"
  printf '#!/bin/sh\n' >"$t/bin/ps"; is 'it ended' '' "$S"; is 'and stays ended' '' "$S"
  mkdir -p "$t/.local/state/herdr/agent-detection/remote"; echo 'id = "claude"' >"$t/.local/state/herdr/agent-detection/remote/claude.toml"
  ev Stop a; [ "$(grep -cE '^id = "(claude|fu_waiting|fu_ask|fu_dialog)"' "$t/.config/herdr/agent-detection/claude.toml")" = 4 ] || { echo "FAIL manifest"; exit 1; }
  ev SessionStart a '"source":"resume"'; is restart '' "$S"
  ev SessionStart a '"source":"startup"'; is 'new session' '' ''
  [ "$(cat "$t/cx.fu:state")" = "$(printf 'done=■ stopped\nidle=■ stopped')" ] && [ ! -s "$t/cx.fu:wait" ] || { echo "FAIL codex"; exit 1; }
  local soon=$(( $(date +%s) + 3600 )) far=$(( $(date +%s) + 90000 )) L; L="limit, resumes after $(at $soon +%H:%M)"
  err() { printf '{"type":"assistant","isApiErrorMessage":true,"error":"%s","sessionId":"l","uuid":"u","cwd":"/x/y","timestamp":"%s","quotaLimits":{"resetsAt":%s},"message":{"content":[{"type":"text","text":"x"}]}}\n' "$1" "$(date -u +%FT%TZ)" "$2" >"$t/tr"; ev StopFailure "${3:-l}" "\"error\":\"$1\",\"transcript_path\":\"$t/tr\""; }
  err rate_limit $soon; is 'usage limit' "$L" "$S"
  ev SessionStart new "\"source\":\"resume\",\"transcript_path\":\"$t/tr\""; is 'moved while limited' "$L" "$S"
  err rate_limit $far; is 'weekly limit' '' "⚠ limit until $(at $far '+%m/%d %H:%M')"
  mkdir -p "$t/.claude/cache/rl-resume"; echo 'cwd:/x' >"$t/.claude/cache/rl-resume/skip"
  err rate_limit $soon; is 'limit that rl_resume skips' '' '⚠ stopped (error)'
  err authentication_failed 0; is 'login error' '' '⚠ stopped (error)'
  err server_error 0; is 'server error' '' '⚠ stopped (error)'
  err server_error 0 auto; is 'server error, autonomous' 'API error, retrying' "$S"
  printf '#!/bin/sh\necho "x 1 1 9 1%% /"\n' >"$t/bin/df"; chmod +x "$t/bin/df"
  ev Stop auto; is 'disk full, autonomous' 'disk full, resumes when there is space' "$S"
  ev Stop a; is 'disk full' '' '⚠ stopped (disk full)'
  echo ok
}

[ "${1:-}" = selftest ] && { selftest; exit; }
# Only in a herdr pane, and not for a `claude -p` that a session runs in its own pane
[ "${HERDR_ENV:-}" = 1 ] && [ -n "${HERDR_PANE_ID:-}" ] && [[ ${CLAUDE_CODE_ENTRYPOINT:-cli} != sdk* ]] || exit 0
if [ "${1:-}" = line ]; then line; else hook; fi
exit 0
