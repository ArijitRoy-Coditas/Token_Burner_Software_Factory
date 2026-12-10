#!/usr/bin/env bash
# Overnight builder: runs the remaining milestones with Claude Code, unattended.
# Each phase is a FRESH `claude -p` session (fresh context). Progress lives in git tags + PROGRESS.md.
# If Claude Code hits a usage limit, the script sleeps and retries until the limit resets.
#
# Usage (from the repo root, in a shell WITHOUT your model keys loaded):
#   systemd-inhibit --what=sleep:idle --why="overnight build" ./overnight/run.sh
# Morning: read overnight-logs/STATUS.md

set -u
cd "$(dirname "$0")/.." || exit 1
REPO="$(pwd)"
LOGS="$REPO/overnight-logs"
mkdir -p "$LOGS"
grep -qxF '/overnight-logs/' .git/info/exclude 2>/dev/null || echo '/overnight-logs/' >> .git/info/exclude

MILESTONES=(M2 M3 M4 M7 M5 M12 M6 M8)
LIMIT_SLEEP=900        # 15 min between retries after a usage limit
ERROR_SLEEP=120        # 2 min between retries after other errors
MAX_TRIES=40           # per phase (~10 hours of limit waits at most)

ALLOWED=(
  "Read" "Edit" "Write" "Glob" "Grep" "TodoWrite" "WebFetch" "WebSearch"
  "Bash(uv *)" "Bash(python *)" "Bash(python3 *)"
  "Bash(git status*)" "Bash(git diff*)" "Bash(git log*)" "Bash(git show*)" "Bash(git add *)"
  "Bash(git init*)" "Bash(git clone*)" "Bash(git worktree*)" "Bash(git rev-parse*)" "Bash(git branch*)"
  "Bash(rg *)" "Bash(ls*)" "Bash(cat *)" "Bash(head *)" "Bash(tail *)" "Bash(wc *)" "Bash(mkdir *)" "Bash(find *)"
  "Bash(npm *)" "Bash(npx *)" "Bash(node *)"
)
DENIED=(
  "Bash(git push*)" "Bash(git commit*)" "Bash(git tag*)" "Bash(git reset*)" "Bash(git checkout*)"
  "Bash(sudo *)" "Bash(curl *)" "Bash(wget *)" "Bash(rm -rf /*)" "Bash(rm -rf ~*)"
)

status() { echo "- $(date '+%H:%M') $*" >> "$LOGS/STATUS.md"; echo "$(date '+%H:%M') $*"; }

model_for() {
  case "$1" in M7|M8) echo sonnet ;; *) echo opus ;; esac
}

common_header() {
  cat <<EOF
You are working unattended overnight on this repo. Nobody will answer questions: make the safest reasonable choice and record it.
First read CLAUDE.md, PROGRESS.md, BUILD_PLAN.md and the SPEC.md sections the milestone names (plus §23).
Never commit, tag, push, or reset git: the calling script does that. Never touch ~/.config or any key file. Tests must not call real model APIs.
If work for this milestone already exists (check git status / git diff and PROGRESS.md notes), continue from it instead of starting over.
Before you finish, update PROGRESS.md: what you did, decisions beyond SPEC (also add them to SPEC.md §23 under a heading for this milestone), anything left unfinished, and anything the human must check in the morning.
EOF
}

extra_for() {
  case "$1" in
    M7) cat <<'EOF'
Additional M7 requirements (add them to SPEC §15 and REQUIREMENTS FR-16 as part of this milestone):
1. "New run" form on the dashboard: textarea for the ticket text, a repo path field, Start button. It writes ticket.md and starts `factory run` as a background process with the same config; the page then follows that run. Only on 127.0.0.1.
2. "Run report" page per run, computed from events.jsonl and state.json: a timeline of stations with start, end and duration; tokens in/out and model calls per station and per role; loop counts (builder runs and review rounds per task, final-gate cycles, CI cycles, retries, fallbacks, tool denials); totals for tokens, cost and wall time; and a list of runs to compare side by side.
3. The same report as `factory report <run_id>` in the CLI (plain text) and as runs/<run_id>/report.json.
EOF
    ;;
    M8) cat <<'EOF'
Additional M8 requirements:
1. Create a small practice app under practice/apps/shop-mini/ as its own git repo (git init inside it): a tiny backend API plus a server-rendered or static HTML page, with an existing test suite of 5-10 passing tests, in Python (FastAPI + pytest) so it runs without network installs beyond uv. Keep it under ~400 lines.
2. Write 3 practice tickets in practice/tickets/ in plain organiser style: (a) a new API endpoint with filtering, (b) a new page that must work on a phone, (c) a bug fix you plant in the app (describe the symptom, not the cause).
3. Do NOT write judge tests in this session. Leave practice/judge_tests/<ticket>/README.md saying they must be written separately.
EOF
    ;;
    *) ;;
  esac
}

prompt_for() {
  local m="$1" phase="$2"
  common_header
  echo
  case "$phase" in
    build)
      echo "Implement milestone $m exactly as its section in BUILD_PLAN.md describes (the prompt block under the heading that starts with \"## $m\"). Write the tests it asks for. Run \`uv run pytest -q\` until green."
      extra_for "$m"
      ;;
    review)
      echo "Fresh-eyes review of milestone $m, which another session just implemented (uncommitted: see git status and git diff). Compare it against BUILD_PLAN.md $m and the SPEC sections it names. Find missing requirements, SPEC deviations, bugs, safety holes and missing tests. Then FIX every blocking item yourself and add tests for them. Skip style nits and anything outside $m. Run \`uv run pytest -q\` until green. Add a short review summary to PROGRESS.md."
      ;;
    fix)
      echo "The test suite is failing after milestone $m. Run \`uv run pytest -q\`, find the root cause, and fix the code (not by deleting or weakening tests). Run it until green."
      ;;
    judge)
      echo "Write judge tests for the practice tickets. Read ONLY practice/tickets/*.md and the practice app under practice/apps/shop-mini/. Do NOT read anything under factory/, prompts/, standards/ or the SPEC. For each ticket write 3-6 pytest tests in practice/judge_tests/<ticket-id>/ that check the ticket's stated behaviour through the app's public API or HTML, as an organiser would. Make sure they FAIL on the current app (the feature isn't built yet). Update practice/repos.yaml so each ticket points at its judge tests."
      ;;
  esac
}

run_phase() {
  local m="$1" phase="$2" tries=0 out err model
  model="$(model_for "$m")"
  [ "$phase" = review ] && model=opus
  while :; do
    tries=$((tries+1))
    out="$LOGS/$m-$phase-$tries.json"; err="$LOGS/$m-$phase-$tries.err"
    status "$m $phase: start (try $tries, model $model)"
    if claude -p "$(prompt_for "$m" "$phase")" \
        --model "$model" --effort high --permission-mode acceptEdits \
        --allowedTools "${ALLOWED[@]}" --disallowedTools "${DENIED[@]}" \
        --max-turns 300 --output-format json >"$out" 2>"$err" \
       && ! grep -q '"is_error": *true' "$out"; then
      status "$m $phase: done"
      return 0
    fi
    if [ "$tries" -ge "$MAX_TRIES" ]; then status "$m $phase: giving up after $tries tries"; return 1; fi
    if grep -qiE 'limit|quota|429|overloaded|rate' "$out" "$err"; then
      status "$m $phase: usage/rate limit, sleeping ${LIMIT_SLEEP}s"; sleep "$LIMIT_SLEEP"
    else
      status "$m $phase: error (see $err), sleeping ${ERROR_SLEEP}s"; sleep "$ERROR_SLEEP"
    fi
  done
}

tests_green() { uv run pytest -q >"$LOGS/$1-pytest.txt" 2>&1; }

checkpoint() {
  local m="$1" tag; tag="$(echo "$m" | tr 'A-Z' 'a-z')-done"
  git add -A && git commit -q -m "$m (overnight build)" && git tag -f "$tag"
  git push -q origin HEAD && git push -q -f origin "$tag" || status "$m: push failed (commit and tag are local)"
  status "$m: committed and tagged $tag"
}

echo "# Overnight build $(date '+%Y-%m-%d %H:%M')" >> "$LOGS/STATUS.md"
for m in "${MILESTONES[@]}"; do
  tag="$(echo "$m" | tr 'A-Z' 'a-z')-done"
  if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then status "$m: already tagged, skipping"; continue; fi
  run_phase "$m" build  || { status "STOPPED at $m build"; exit 1; }
  run_phase "$m" review || { status "STOPPED at $m review"; exit 1; }
  if [ "$m" = M8 ]; then run_phase "$m" judge || status "$m judge tests: failed, write them by hand"; fi
  fixes=0
  until tests_green "$m"; do
    fixes=$((fixes+1))
    if [ "$fixes" -gt 2 ]; then status "STOPPED: $m tests still red after 2 fix sessions (see $LOGS/$m-pytest.txt)"; exit 1; fi
    run_phase "$m" fix || { status "STOPPED at $m fix"; exit 1; }
  done
  checkpoint "$m"
done
status "ALL MILESTONES DONE"
