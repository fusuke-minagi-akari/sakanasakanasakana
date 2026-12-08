#!/bin/sh
# Jump to the Nth agent needing attention: blocked (asking you) first, then done.
# Within each group, newest workspace first, matching the priority panel's top-down order.
# ponytail: CLI exposes no status timestamps, so "newest" = list order reversed.

set -eu

index=${1:?agent index required}
pane_id=$(herdr agent list \
  | jq -r --argjson n "$index" '.result.agents | reverse
      | map(select(.agent_status == "blocked")) + map(select(.agent_status == "done"))
      | .[$n - 1].pane_id // empty')

if [ -n "$pane_id" ]; then
  herdr agent focus "$pane_id"
else
  herdr notification show "Herdr" --body "No blocked/done agent at position $index" --sound none >/dev/null 2>&1 || true
fi
