#!/usr/bin/env bash
# render.sh <session_id>  -> "▶ summary <bar> 3/10 30% · 4m ago" for the Claude status line, or nothing.
# Bar style matches claude-status/ratelimit.sh: colored eighth-block fill on a gray track.
id=${1:-}; f=${JOBBAR_DIR:-$HOME/.cache/jobbar}/$id.json
[[ $id =~ ^[A-Za-z0-9_-]+$ ]] && [ -f "$f" ] || exit 0
IFS=$'\t' read -r sum d t age < <(jq -r '[.summary[0:60], ([.done, .total] | min), .total,
  ((now - .updated) / 60 | floor)] | @tsv' "$f" 2>/dev/null) || exit 0
[[ $d =~ ^[0-9]+$ && $t =~ ^[1-9][0-9]*$ ]] || exit 0
W=10 CH=(' ' '▏' '▎' '▍' '▌' '▋' '▊' '▉')
e=$(( d * W * 8 / t )) full=$(( e / 8 )) bar=""
for (( i=0; i<full; i++ )); do bar+="█"; done
(( full < W )) && bar+="${CH[$(( e % 8 ))]}" && full=$(( full + 1 ))
for (( ; full<W; full++ )); do bar+=" "; done
ago=""; (( age >= 2 )) && ago=" · ${age}m ago"
printf '▶ %s \033[32m\033[48;5;238m%s\033[0m %d/%d %d%%%s' "$sum" "$bar" "$d" "$t" $(( d * 100 / t )) "$ago"
