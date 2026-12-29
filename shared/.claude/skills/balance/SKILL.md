---
name: balance
description: Balance Claude work across the claude, claude-c and claude-c2 accounts by weekly usage left - shows every account's 5h/7d usage and moves other Claude windows (herdr panes) to the account with more headroom, including busy ones as soon as their current turn ends. Use when the user says "/balance", "balance my token usage", "which account should I use", "am I on the right account", or before starting a long job. Works from any account, in any window.
allowed-tools: Bash(python3 *) Bash(pgrep *) Bash(tail *) Bash(sleep *) Bash(kill *)
---

# balance: spread Claude windows over claude / claude-c / claude-c2 by weekly headroom

1. Show usage: `python3 ~/.claude/scripts/acct_pick.py --codex` (print the table as-is).
2. If a balancer is already running (`pgrep -f "acct_pick.py --balance"` prints a pid), don't start another: show
   `tail -20 ~/.claude/cache/acct-usage/balance.log` and stop.
3. Start it: `python3 ~/.claude/scripts/acct_pick.py --balance --apply --wait 4 --detach` (4 = hours to keep
   going; use the user's number if they gave one, and `--max N` if they gave a count). Running /balance is the
   user's go-ahead; don't ask again.
4. `sleep 20`, then show `tail -40 ~/.claude/cache/acct-usage/balance.log` summarised: target, windows moved now,
   windows it will move when they free up, and a one-line count of the permanent blockers. Mention the log path.
   Any `NEEDS ATTENTION` / `FAILED` line: name the pane and what it says; don't retry it yourself.
5. This window is never moved. If the table's best account isn't this session's (`claude-c` /
   `claude-c2` if `$CLAUDE_CONFIG_DIR` ends in `/.claude-c` / `/.claude-c2`, else `claude`), say: quit, run `swap-auto`, pick this session, type
   "continue". Never start this session under another account yourself (one session open under two accounts
   at once corrupts its transcript).
6. If an account shows "no data" or a data age over ~12h, say its numbers may be stale: they update only while a
   session of that account is open on this machine.

To stop the background balancer: `kill <pid>` (the pid from `pgrep -f "acct_pick.py --balance"`). It finishes the
moves in progress, then stops ("stopped on request" in the log). Before each `/exit` the log already holds what
that window will need, so even a hard kill leaves a record.

How it decides (all in `acct_pick.py`: `plan()`, `movable()`, `_move()`, `finish()`):
- target: each account gets a share of the live windows proportional to its score (weekly % left ÷ days to
  reset; 5h ≥ 90% used → 0). Within one window of target → nothing moves. Most recently active windows first,
  at most 3 per minute (each move makes the new account re-read the window's whole context once, uncached).
  One try per window per run; if the target flips direction mid-run it stops instead of moving windows back.
- waits for (and then moves): a turn in progress, a turn that ended < 90 s ago, a running background shell, subagent
  or workflow, a loop waking within 2.5 min, unsent text in the prompt (dim suggested-prompt text doesn't count),
  the window you are in (herdr focus), a pending offload job.
- carries over:
  - /loop wakeups (ScheduleWakeup), crons (CronCreate) and Monitors. They live only in the old process. It reads
    them from the transcript, then takes the `/exit` "Background work is running" list as the final word (tasks
    stopped from the "↓ to manage" menu leave no trace in the transcript), answers "Exit and stop tasks" (never
    "Move to background": the old process would keep the session open), and after the resume asks the session to
    re-create exactly those, then checks the new process holds the same set ("re-created N/N"). If the list shows
    anything else (a shell, an agent), it picks "Stay" and leaves the window. A loop's next wake can shift by up
    to a minute; re-created monitors start their script over (may re-report events they already reported).
  - unfinished work: if the last turn ended in an API error (usually the usage limit), the session is told to continue
    that work by itself, no prompt from the user ("continuing its cut-off work" in the log). A loop whose turn was cut
    off is re-created too, with a wakeup in 20 min as a fallback. Work that was finished, that the user interrupted, or
    that waits for the user's decision is not restarted.
  - a running background process, when the window is stuck on a usage limit: `/exit` would kill it, so only the Claude
    process is ended (SIGKILL, between turns) and the process keeps running. The resumed session gets its process group
    and output file (hard link in `~/.claude/cache/acct-usage/kept/`), and waits for it instead of starting it again
    ("kept running: <pgid>" in the log). Only for processes that write to a file and have their own process group, and
    only without crons/monitors; otherwise, and for windows that can still work, it waits for the process to end.
  - the Bash working directory: a restart puts Bash back in the launch folder, so if the session had `cd`'d
    elsewhere it is told to `cd` back.
  - the jobbar progress line (copied to the new session id).
- never moves: artifact watches (`⧉` in the footer, or the session used Artifact/ArtifactComments: the watch belongs
  to the account), plan / accept-edits mode switched on in the window (a restart resets it to the launch mode),
  TeamCreate teams, windows not started from their pane's shell or with launch flags it doesn't know, windows
  outside herdr, other machines, Codex.
- not carried over: `/model`, `/effort` or `/add-dir` changed inside the window (the launch flags are kept).
- a move: `/exit`, wait for the shell to get the terminal back, `claude --resume <id>` in the same pane under
  the other account (flags kept), answer "belongs to another account" → "Copy to … and continue" → "Continue"
  (shares the history with that account; the user chose 2026-12-11 to auto-confirm) or folder trust → "Yes".
  That dialog can also appear only at the first message after the resume; for a moved window with nothing to
  tell it, that is the user's next prompt (pick "Copy to … and continue", as with swap-c).
  A copy can give the window a new session id.

Tests: `python3 ~/.claude/scripts/acct_pick.py --selftest`; one pane: `--move PANE claude|claude-c|claude-c2` (waits for a
busy window if `ACCT_PICK_MOVE_WAIT_H` is set); a subset: `--balance --apply --only PANE,PANE`.
