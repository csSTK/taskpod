#!/usr/bin/env bash
# Taskpod runner entrypoint, `plain` pipeline (BUILD_SPEC 10.3).
#
# clone -> claude -p -> commit -> push, then a JSON result in the termination log.
# Never pushes to the base branch, never opens a pull request.
set -uo pipefail

WORKDIR="${TASKPOD_WORKDIR:-/work}"
REPO_DIR="$WORKDIR/repo"
PROMPT_FILE="${TASKPOD_PROMPT_FILE:-/task/prompt.md}"
GIT_TOKEN_FILE="${TASKPOD_GIT_TOKEN_FILE:-/secrets/git/token}"
TERMINATION_LOG="${TASKPOD_TERMINATION_LOG:-/dev/termination-log}"
LIB_DIR="${TASKPOD_LIB_DIR:-/usr/local/lib/taskpod}"
REMOTE_URL="${TASKPOD_GIT_REMOTE_URL:-https://${TASKPOD_GIT_HOST:-}/${TASKPOD_REPO:-}.git}"
MAX_MESSAGE_BYTES=4000  # Kubernetes keeps at most 4096 bytes

log() { echo "[taskpod] $*"; }

# Writes the termination message and exits. Truncates the summary by bytes until it fits.
finish() {
  trap - ERR
  local result="$1" commit="${2:-}" summary="${3:-}" limit=2000 message clipped
  while :; do
    # iconv -c drops a multi-byte character cut in half by head -c.
    clipped="$(printf '%s' "$summary" | head -c "$limit" | iconv -f UTF-8 -t UTF-8 -c || true)"
    message="$(jq -cn --arg r "$result" --arg c "$commit" --arg s "$clipped" \
      '{result: $r} + (if $c != "" then {commit: $c} else {} end) + (if $s != "" then {summary: $s} else {} end)')"
    [ "$(printf '%s' "$message" | wc -c)" -le "$MAX_MESSAGE_BYTES" ] && break
    limit=$((limit / 2))
  done
  printf '%s' "$message" > "$TERMINATION_LOG"
  log "result: $result"
  [ "$result" = "ok" ] && exit 0 || exit 1
}

trap 'finish error "" "entrypoint failed unexpectedly at line $LINENO"' ERR

if [ "$(id -u)" = "0" ]; then
  finish error "" "The runner must not run as root"
fi
for var in TASKPOD_REPO TASKPOD_GIT_HOST TASKPOD_BASE_BRANCH TASKPOD_WORK_BRANCH TASKPOD_TITLE TASKPOD_TASK_ID; do
  [ -n "${!var:-}" ] || finish error "" "$var is not set"
done
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  finish error "" "ANTHROPIC_API_KEY must not be set in subscription mode"
fi

# 1. Git identity and a credential helper that reads the token file on every call, so the
#    orchestrator's refreshed token is picked up. The token never enters a URL or git config.
git config --global user.name "${TASKPOD_GIT_AUTHOR_NAME:-Taskpod}"
git config --global user.email "${TASKPOD_GIT_AUTHOR_EMAIL:-taskpod@users.noreply.github.com}"
git config --global init.defaultBranch main
git config --global credential."https://${TASKPOD_GIT_HOST}".helper \
  "!f() { test \"\$1\" = get || exit 0; echo username=x-access-token; printf 'password=%s\n' \"\$(cat '$GIT_TOKEN_FILE')\"; }; f"

# 2. Clone and create the work branch.
log "cloning ${TASKPOD_REPO} (${TASKPOD_BASE_BRANCH})"
if ! git clone --quiet --branch "$TASKPOD_BASE_BRANCH" "$REMOTE_URL" "$REPO_DIR" 2>&1; then
  finish clone_failed "" "git clone of ${TASKPOD_REPO} branch ${TASKPOD_BASE_BRANCH} failed"
fi
cd "$REPO_DIR" || finish clone_failed "" "clone directory missing"
git checkout --quiet -b "$TASKPOD_WORK_BRANCH"
BASE_SHA="$(git rev-parse HEAD)"

# 3. Run Claude Code headless. Fixed instructions wrap the task text.
TASK_PROMPT="$WORKDIR/prompt.md"
{
  cat <<'EOF'
You are working on a task in a cloned Git repository, in a sandbox with no human available.
Rules:
- Work only inside the current repository directory.
- Do not run `git push`, do not create branches, and do not open pull requests. The change is
  committed and pushed for you after you finish.
- If the project has tests, run the relevant ones and make them pass.
- Finish with a short summary of what you changed and why.

The task:

EOF
  cat "$PROMPT_FILE"
} > "$TASK_PROMPT"

log "running claude (max turns ${TASKPOD_MAX_TURNS:-80})"
CLAUDE_LOG="$WORKDIR/claude.jsonl"
claude -p "$(cat "$TASK_PROMPT")" \
  --output-format stream-json --verbose \
  --max-turns "${TASKPOD_MAX_TURNS:-80}" \
  --dangerously-skip-permissions \
  < /dev/null 2> "$WORKDIR/claude.stderr" \
  | tee "$CLAUDE_LOG" | jq -R -r --unbuffered -f "$LIB_DIR/condense.jq" || true

IFS=$'\t' read -r CODE SUMMARY < <(jq -nR -r -f "$LIB_DIR/result.jq" < "$CLAUDE_LOG") || true
CODE="${CODE:-error}"
if [ "$CODE" != "ok" ]; then
  # Keep the raw final events in the task log, so every failure leaves a real sample for
  # the result mapping (DECISIONS.md: plan_limit). Only error and limit events, no content.
  jq -R -c 'fromjson? | select(.type == "result" or .type == "rate_limit_event"
             or (.type == "system" and .subtype == "api_retry"))
            | del(.usage, .modelUsage, .model_usage_since_last_result, .subagent_stats, .permission_denials)' \
    < "$CLAUDE_LOG" | tail -n 5 | sed 's/^/[taskpod] claude event: /' || true
  if [ "$CODE" = "error" ] && [ -s "$WORKDIR/claude.stderr" ]; then
    SUMMARY="${SUMMARY:-$(tail -c 1000 "$WORKDIR/claude.stderr")}"
  fi
  finish "$CODE" "" "$SUMMARY"
fi

# 4. Anything to commit? The agent may have committed despite the instructions; keep that.
git add -A
if git diff --cached --quiet && [ "$(git rev-parse HEAD)" = "$BASE_SHA" ]; then
  finish no_changes "" "$SUMMARY"
fi

# 5. Commit and push the work branch only.
if ! git diff --cached --quiet; then
  git commit --quiet -m "$TASKPOD_TITLE" -m "Task: $TASKPOD_TASK_ID"
fi
COMMIT="$(git rev-parse HEAD)"
log "pushing ${TASKPOD_WORK_BRANCH} (${COMMIT})"
if ! git push --quiet origin "HEAD:refs/heads/${TASKPOD_WORK_BRANCH}" 2>&1; then
  finish push_failed "$COMMIT" "git push of ${TASKPOD_WORK_BRANCH} failed"
fi

# 6. Result.
finish ok "$COMMIT" "$SUMMARY"
