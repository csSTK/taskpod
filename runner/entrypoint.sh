#!/usr/bin/env bash
# Taskpod runner entrypoint (BUILD_SPEC 10.3 and 10.5).
#
# Shared setup, then the pipeline from TASKPOD_PIPELINE:
#   plain     clone -> claude -p -> commit -> push the work branch
#   wavework  clone -> text-to-task -> next-task -> push the work branch (wavework.sh)
#   factory   clone -> the steps of the factory TASKPOD_FACTORY -> push the work branch (factory.sh)
# Ends with a JSON result in the termination log. Never pushes to the base branch,
# never opens a pull request.
set -uo pipefail

WORKDIR="${TASKPOD_WORKDIR:-/work}"
REPO_DIR="$WORKDIR/repo"
PROMPT_FILE="${TASKPOD_PROMPT_FILE:-/task/prompt.md}"
GIT_TOKEN_FILE="${TASKPOD_GIT_TOKEN_FILE:-/secrets/git/token}"
CLAUDE_TOKEN_FILE="${TASKPOD_CLAUDE_TOKEN_FILE:-/secrets/claude/token}"
CLAUDE_TOKEN_FD_VAR=""  # set when the credential goes to claude through a file descriptor
TERMINATION_LOG="${TASKPOD_TERMINATION_LOG:-/dev/termination-log}"
LIB_DIR="${TASKPOD_LIB_DIR:-/usr/local/lib/taskpod}"
REMOTE_URL="${TASKPOD_GIT_REMOTE_URL:-https://${TASKPOD_GIT_HOST:-}/${TASKPOD_REPO:-}.git}"
PIPELINE="${TASKPOD_PIPELINE:-plain}"
MAX_TURNS="${TASKPOD_MAX_TURNS:-80}"
CLAUDE_EXIT_GRACE="${TASKPOD_CLAUDE_EXIT_GRACE:-60}"  # seconds of quiet after the result event
MAX_MESSAGE_BYTES=4000  # Kubernetes keeps at most 4096 bytes
# The time limit counts from here: TASKPOD_DEADLINE is its end as a Unix time. An older orchestrator
# sends only TASKPOD_DEADLINE, counted from the Job's creation.
if [[ "${TASKPOD_TIME_LIMIT_SECONDS:-}" =~ ^[0-9]+$ ]]; then
  TASKPOD_DEADLINE=$(($(date +%s) + TASKPOD_TIME_LIMIT_SECONDS))
fi
# Partial work (BUILD_SPEC 10.3): stop the agent this many seconds before TASKPOD_DEADLINE, after
# which the Job's deadline kills the pod, so its work can still be committed and pushed.
SAVE_RESERVE="${TASKPOD_SAVE_RESERVE_SECONDS:-120}"
SOFT_DEADLINE=""
if [[ "${TASKPOD_DEADLINE:-}" =~ ^[0-9]+$ ]]; then SOFT_DEADLINE=$((TASKPOD_DEADLINE - SAVE_RESERVE)); fi
TERM_PUSH_TIMEOUT="${TASKPOD_TERM_PUSH_TIMEOUT:-10}"  # must fit in the pod's termination grace period
SAVE_ENABLED=""    # set while an agent may have changed the working tree
BASE_SHA=""        # the commit the work started from (base branch, or TASKPOD_CONTINUE_BRANCH)
PARTIAL_BRANCH=""  # set once partial work is on the remote work branch
LOCAL_ORIGIN=""    # a factory in local-origin mode: its local bare origin (factory.sh)
PARTIAL_COMMIT=""
CLAUDE_PID=""
CLAUDE_LOG_RUNNING=""  # stream-json log of the session in progress, for its usage on SIGTERM
USAGE_PARTS=""         # usage.jq output of each finished session, one per line
TIMED_OUT=""
BG_PID=""        # the command `interruptible` waits for, stopped on SIGTERM
RESULT_FINAL=""  # the result code, once the written result stays whatever happens after it
# Network limits. The first two cover a connection that goes silent, which Git would otherwise wait
# for without end: Git gives up when less than 1 byte/s arrives for GIT_STALL_SECONDS (GitHub sends
# keep-alives while it works), however long a transfer that still moves takes. GIT_TIMEOUT is
# the limit for one Git call, generous enough for a large repository on a slow link.
GIT_STALL_SECONDS="${TASKPOD_GIT_STALL_SECONDS:-300}"
GIT_TIMEOUT="${TASKPOD_GIT_TIMEOUT_SECONDS:-3600}"
# Disk guard: the kubelet evicts a pod over its ephemeral-storage limit at once (SIGTERM, then
# SIGKILL within seconds), too fast to save any work. So while an agent runs, the runner measures
# what the sandbox has written (the work volume, $HOME, /tmp) every DISK_CHECK_SECONDS and stops
# the agent once that reaches DISK_STOP_PERCENT of TASKPOD_DISK_LIMIT_BYTES; the work is then
# saved as for a timeout and the result is disk_limit.
DISK_LIMIT="${TASKPOD_DISK_LIMIT_BYTES:-}"
DISK_CHECK_SECONDS="${TASKPOD_DISK_CHECK_SECONDS:-60}"
DISK_STOP_PERCENT="${TASKPOD_DISK_STOP_PERCENT:-85}"
DISK_FILE="$WORKDIR/.taskpod-disk"
DISK_PID=""          # the measurement in progress
DISK_CHECKED_AT=-1   # $SECONDS when the last one started
DISK_LOGGED_PERCENT=40  # use is logged at every 10% step above this
DISK_FULL=""         # the summary once the guard stopped the agent

RESETS_AT=""  # plan_limit: when the limit resets (epoch seconds), set by classify
log() { echo "[taskpod] $*"; }
# step <id> <title>: starts a step on the task page (BUILD_SPEC 10.6). The orchestrator stores the
# line like any other; the page groups the log lines after it under this step.
step() { echo "TASKPOD_STEP $1 $2"; }

# add_usage <log file>: adds the usage figures of one Claude Code session (usage.jq).
add_usage() {
  local part
  part="$(grep -F -e '"type":"result"' -e '"type":"assistant"' "$1" 2>/dev/null \
    | jq -nR -c -f "$LIB_DIR/usage.jq" 2>/dev/null || true)"
  [ -z "$part" ] || USAGE_PARTS="${USAGE_PARTS}${part}"$'\n'
}

# sum_usage: the usage of all sessions of this attempt as one compact object (BUILD_SPEC 10.3),
# or nothing before the first session. `partial` when a session's figures are estimated.
sum_usage() {
  [ -n "$USAGE_PARTS" ] || return 0
  printf '%s' "$USAGE_PARTS" | jq -s -c '
    def total(f): map(f // 0) | add;
    {sessions: total(.sessions), turns: total(.turns), peak_turns: (map(.peak_turns // 0) | max),
     input_tokens: total(.input_tokens), output_tokens: total(.output_tokens),
     cache_read_tokens: total(.cache_read_tokens), cache_creation_tokens: total(.cache_creation_tokens),
     cost_usd: (map(.cost_usd | numbers) | if length > 0 then add * 10000 | round / 10000 else null end),
     models: ([.[].models[]?] | unique | .[:4]), claude_ms: total(.claude_ms)}
    + (if any(.[]; .partial == true or .cost_usd == null) then {partial: true} else {} end)' 2>/dev/null || true
}

# write_result <result> [commit] [summary]: writes the termination message. Truncates the summary
# by bytes until it fits. A plan_limit result carries `resets_at` when Claude Code reported it, a
# failed run that pushed partial work carries `partial_branch`, and once a session ran, `usage`
# holds the attempt's turns, tokens and API-equivalent cost (BUILD_SPEC 10.3).
write_result() {
  local result="$1" commit="${2:-}" summary="${3:-}" limit=2000 message clipped usage
  usage="$(sum_usage)"
  [ "$result" != stopped ] || summary="$(needs_first "$summary")"
  while :; do
    # iconv -c drops a multi-byte character cut in half by head -c.
    clipped="$(printf '%s' "$summary" | head -c "$limit" | iconv -f UTF-8 -t UTF-8 -c || true)"
    message="$(jq -cn --arg r "$result" --arg c "$commit" --arg s "$clipped" --arg ra "$RESETS_AT" \
      --arg p "$PARTIAL_BRANCH" --arg i "${IMPLEMENTED:-}" --arg u "$usage" \
      '{result: $r} + (if $c != "" then {commit: $c} else {} end) + (if $s != "" then {summary: $s} else {} end)
       + (if $r == "plan_limit" and ($ra | test("^[0-9]+$")) then {resets_at: ($ra | tonumber)} else {} end)
       + (if $p != "" then {partial_branch: $p} else {} end)
       + (if $i != "" then {implemented: true} else {} end)
       + (if $u != "" then {usage: ($u | fromjson)} else {} end)')"
    [ "$(printf '%s' "$message" | wc -c)" -le "$MAX_MESSAGE_BYTES" ] && break
    limit=$((limit / 2))
  done
  printf '%s' "$message" > "$TERMINATION_LOG"
}

# needs_first <summary>: moves the agent's `TASKPOD_NEEDS <kind>: <text>` line (UNATTENDED_PROMPT in
# wavework.sh) to the start, where cutting a long summary cannot lose it.
needs_first() {
  local line
  line="$(grep -E '^[`*]*TASKPOD_NEEDS ' <<<"$1" | tail -n 1 | tr -d '`*')"
  [ -n "$line" ] || { printf '%s' "$1"; return 0; }
  printf '%s\n\n%s' "${line:0:400}" "$(grep -vE '^[`*]*TASKPOD_NEEDS ' <<<"$1")"
}

# Writes the termination message and exits.
finish() {
  trap - ERR
  write_result "$@"
  log "result: $1"
  [ "$1" = "ok" ] && exit 0 || exit 1
}

# interruptible <command...>: runs the command in the background and waits for it. bash handles a signal
# only once the foreground command has ended, so everything that can take long runs through this:
# the SIGTERM handler then starts at once.
interruptible() {
  local code=0
  "$@" &
  BG_PID=$!
  wait "$BG_PID" || code=$?
  BG_PID=""
  return "$code"
}

# net <seconds> <command...>: a network command, for at most <seconds> and not past the last 30 s
# before the Job's deadline (kept for writing the result).
net() {
  local limit="$1" left
  shift
  if [ -n "$SOFT_DEADLINE" ]; then
    left=$((TASKPOD_DEADLINE - 30 - $(date +%s)))
    [ "$left" -ge "$limit" ] || limit="$left"
    [ "$limit" -ge 1 ] || limit=1  # 0 would mean no limit
  fi
  interruptible timeout --kill-after=5 "$limit" "$@"
}

# git_net <git args...>: a Git command that talks to the remote.
git_net() { net "$GIT_TIMEOUT" git "$@"; }

# retry <command...>: up to 3 attempts, 5 and 10 seconds apart. For network steps (clone, push,
# beads sync), which can fail transiently (seen: a TLS handshake reset on push).
retry() {
  local attempt=1
  until "$@"; do
    [ "$attempt" -ge "${RETRY_ATTEMPTS:-3}" ] && return 1
    log "attempt ${attempt} failed, retrying in $((attempt * 5))s: $1 ${2:-}"
    interruptible sleep $((attempt * 5))
    attempt=$((attempt + 1))
  done
}

# gib <bytes>: e.g. "6.3 GiB".
gib() { awk -v b="$1" 'BEGIN { printf "%.1f GiB", b / 1073741824 }'; }

# check_disk: the disk guard (see DISK_LIMIT), called once a second while an agent runs. Starts a
# measurement in the background every DISK_CHECK_SECONDS (du takes a while on a large tree; one
# at a time) and reads the last finished one. Logs the use at every 10% step above
# DISK_LOGGED_PERCENT, with the test database and the agent's checkouts apart from $HOME and /tmp,
# so a run that fills its disk shows what filled it. Returns 1 and sets DISK_FULL at the limit.
check_disk() {
  [[ "$DISK_LIMIT" =~ ^[0-9]+$ ]] && [ "$DISK_LIMIT" -gt 0 ] || return 0
  local used pct detail
  if [ -n "$DISK_PID" ] && ! kill -0 "$DISK_PID" 2>/dev/null; then
    wait "$DISK_PID" 2>/dev/null
    DISK_PID=""
    # du counts a file once, under the first argument that has it: /work/postgres apart.
    used="$(tail -n 1 "$DISK_FILE" 2>/dev/null | cut -f1)"
    if [[ "$used" =~ ^[0-9]+$ ]]; then
      used=$((used * 1024))
      pct=$((used * 100 / DISK_LIMIT))
      if [ "$pct" -ge "$DISK_STOP_PERCENT" ] || [ "$pct" -ge $((DISK_LOGGED_PERCENT + 10)) ]; then
        DISK_LOGGED_PERCENT=$((pct / 10 * 10))
        detail="$(head -n -1 "$DISK_FILE" | awk -F '\t' '{ printf "%s%s %.1f GiB", (NR > 1 ? ", " : ""), $2, $1 / 1048576 }')"
        log "disk use $(gib "$used") of the $(gib "$DISK_LIMIT") limit (${pct}%): ${detail}"
      fi
      if [ "$pct" -ge "$DISK_STOP_PERCENT" ]; then
        log "the sandbox's disk is nearly full; stopping claude to save its work before the pod is evicted"
        DISK_FULL="Stopped at $(gib "$used") of the sandbox's $(gib "$DISK_LIMIT") disk limit, before \
Kubernetes would evict the pod (${detail}). Raise the ephemeral-storage limit (sandbox.resources) \
or have the project's tests clean up after themselves, then continue the task."
        return 1
      fi
    fi
  fi
  if [ -z "$DISK_PID" ] && { [ "$DISK_CHECKED_AT" -lt 0 ] || [ $((SECONDS - DISK_CHECKED_AT)) -ge "$DISK_CHECK_SECONDS" ]; }; then
    DISK_CHECKED_AT=$SECONDS
    nice -n 19 du -skxc "$WORKDIR/postgres" "$WORKDIR" "$HOME" /tmp /var/tmp > "$DISK_FILE" 2>/dev/null &
    DISK_PID=$!
  fi
  return 0
}

# push_work <git push args...>: the final push of the work, retried for up to PUSH_RETRY_SECONDS
# with pauses growing from 5 s to a minute, and not past the Job's deadline. The work exists only
# in this pod until it is pushed, so a few minutes of waiting beat losing hours of agent work
# (seen: the cluster's network refused connections to the egress proxy for about a minute while
# the control plane was overloaded). The window limits the retries, not a push that is still
# moving. Stops at once when GitHub rejects the ref (a ruleset, the
# Workflows permission): trying again won't change that. All output also goes to $PUSH_LOG.
PUSH_LOG="$WORKDIR/push.log"
PUSH_RETRY_SECONDS="${TASKPOD_PUSH_RETRY_SECONDS:-1200}"
push_work() {
  local attempt=1 pause out="$WORKDIR/push.attempt" stop_at=$((SECONDS + PUSH_RETRY_SECONDS))
  if [ -n "$SOFT_DEADLINE" ]; then
    # Leave the last 30 s to write the result before the Job's deadline kills the pod.
    local left=$((TASKPOD_DEADLINE - 30 - $(date +%s)))
    [ "$left" -lt "$PUSH_RETRY_SECONDS" ] && stop_at=$((SECONDS + left))
  fi
  : > "$PUSH_LOG"
  until git_net "$@" > "$out" 2>&1; do
    tee -a "$PUSH_LOG" < "$out"
    grep -q -e '\[remote rejected\]' -e '! \[rejected\]' "$out" && return 1
    pause=$((attempt * 5))
    [ "$pause" -gt 60 ] && pause=60
    [ $((SECONDS + pause)) -ge "$stop_at" ] && return 1
    log "push attempt ${attempt} failed, retrying in ${pause}s"
    interruptible sleep "$pause"
    attempt=$((attempt + 1))
  done
  tee -a "$PUSH_LOG" < "$out"
}

# push_failed_summary: the result summary after push_work failed. Names GitHub's reason for a
# rejected ref, and what to change when the App lacks the Workflows permission.
push_failed_summary() {
  local summary="git push of ${TASKPOD_WORK_BRANCH} failed" why
  why="$(sed -n 's/^.*\[remote rejected\][^(]*(\(.*\))$/\1/p' "$PUSH_LOG" 2>/dev/null | tail -n 1)"
  [ -z "$why" ] || summary="${summary}: ${why}"
  # shellcheck disable=SC2016  # literal backticks from GitHub's message
  if grep -q 'without `workflows` permission' "$PUSH_LOG" 2>/dev/null; then
    summary="${summary}. The work changes .github/workflows: give the GitHub App the Workflows: read \
and write permission and accept it in the App's installation."
  fi
  printf '%s' "$summary"
}

# publish_work <git dir> <commit>: the final push of the finished work to TASKPOD_WORK_BRANCH. Sets
# PUSHED to the branch's new head. When the branch moved during the run (someone pushed to the pull
# request), merges the new commits and pushes again. If GitHub still refuses, the work is saved
# where it can be (rescue_work), since this pod holds the only copy, and the run ends push_failed.
publish_work() {
  local gitdir="$1" summary round
  PUSHED="$2"
  for round in 1 2 3; do
    push_work -C "$gitdir" push --quiet --no-verify "$REMOTE_URL" "${PUSHED}:refs/heads/${TASKPOD_WORK_BRANCH}" && return 0
    if [ "$round" = 3 ] || ! grep -q -e '! \[rejected\]' "$PUSH_LOG" || ! merge_moved_branch "$gitdir"; then break; fi
  done
  SAVE_ENABLED=""  # partial work would go to the same branch the same way
  summary="$(push_failed_summary)"
  write_result push_failed "$PUSHED" "$summary"  # survives a kill during the rescue
  RESULT_FINAL=push_failed
  RESCUED=""
  rescue_work "$gitdir"
  finish push_failed "${PARTIAL_COMMIT:-$PUSHED}" "${summary}${RESCUED:+ ${RESCUED}}"
}

# merge_moved_branch <git dir>: merges the remote work branch into $PUSHED, in a worktree of its own
# (<git dir> may be bare). Not for a merge fix: its commit is merged into the base branch without
# another look, so it must not bring in commits nobody approved.
merge_moved_branch() {
  local gitdir="$1" theirs wt merged=""
  [ "${TASKPOD_MERGE_BASE:-}" != 1 ] || return 1
  log "${TASKPOD_WORK_BRANCH} moved during the run; merging its new commits"
  retry git_net -C "$gitdir" fetch --quiet "$REMOTE_URL" "refs/heads/${TASKPOD_WORK_BRANCH}" 2>&1 || return 1
  theirs="$(git -C "$gitdir" rev-parse -q --verify FETCH_HEAD)" || return 1
  wt="$(mktemp -d "$WORKDIR/moved.XXXXXX")" || return 1
  if git -C "$gitdir" -c core.hooksPath=/dev/null worktree add --quiet --force --detach "$wt" "$PUSHED" 2>&1 \
      && git -C "$wt" -c core.hooksPath=/dev/null merge --quiet --no-edit --no-verify \
           -m "Merge new commits of ${TASKPOD_WORK_BRANCH}" "$theirs" 2>&1; then
    merged="$(git -C "$wt" rev-parse HEAD)"
  fi
  git -C "$gitdir" worktree remove --force "$wt" > /dev/null 2>&1 || true
  [ -n "$merged" ] || { log "warning: the new commits of ${TASKPOD_WORK_BRANCH} conflict with this run's work"; return 1; }
  PUSHED="$merged"
}

# rescue_work <git dir>: after a refused final push, saves $PUSHED on a branch of its own next to the
# work branch, or, when only changes to .github/workflows were refused, the rest of the work as
# partial work on the work branch. Sets RESCUED to a sentence for the summary. Best effort.
rescue_work() {
  local gitdir="$1" sha="$PUSHED" ref="${TASKPOD_WORK_BRANCH}-saved-${PUSHED:0:8}" what="The work is"
  # shellcheck disable=SC2016  # literal backticks from GitHub's message
  if grep -q 'without `workflows` permission' "$PUSH_LOG" 2>/dev/null; then
    sha="$(without_workflows "$gitdir" "$PUSHED")" && [ -n "$sha" ] || return 0
    what="The work without its changes to .github/workflows (they are in the log) is"
    # A revision's work branch is an open pull request: half of the work does not belong there.
    [ "${TASKPOD_SAVE_PARTIAL:-1}" = 0 ] || ref="$TASKPOD_WORK_BRANCH"
    log "changes to .github/workflows that could not be pushed:"
    git -C "$gitdir" diff "$BASE_SHA" "$PUSHED" -- .github/workflows 2>/dev/null | head -c 50000 || true
  fi
  if ! retry git_net -C "$gitdir" push --quiet --no-verify "$REMOTE_URL" "${sha}:refs/heads/${ref}" 2>&1; then
    log "warning: the work could not be saved on ${ref} either"
    return 0
  fi
  log "saved the work on ${ref} (${sha})"
  RESCUED="${what} saved on the branch ${ref}."
  if [ "$ref" = "$TASKPOD_WORK_BRANCH" ]; then
    PARTIAL_BRANCH="$ref"
    PARTIAL_COMMIT="$sha"
    RESCUED="${RESCUED} Continue the task from there."
  fi
}

# without_workflows <git dir> <commit>: prints a commit on top of $BASE_SHA with the files of <commit>,
# but .github/workflows as in $BASE_SHA. One commit, because GitHub checks every pushed commit.
# Prints nothing when no other change is left.
without_workflows() {
  local gitdir="$1" commit="$2" index tree
  index="$WORKDIR/rescue.index"
  rm -f "$index"
  GIT_INDEX_FILE="$index" git -C "$gitdir" read-tree "$commit" || return 1
  GIT_INDEX_FILE="$index" git -C "$gitdir" rm -r --cached --quiet --ignore-unmatch -- .github/workflows > /dev/null || return 1
  if git -C "$gitdir" cat-file -e "${BASE_SHA}:.github/workflows" 2>/dev/null; then
    GIT_INDEX_FILE="$index" git -C "$gitdir" read-tree --prefix=.github/workflows/ "${BASE_SHA}:.github/workflows" || return 1
  fi
  tree="$(GIT_INDEX_FILE="$index" git -C "$gitdir" write-tree)" || return 1
  [ "$tree" != "$(git -C "$gitdir" rev-parse "${BASE_SHA}^{tree}")" ] || return 0
  git -C "$gitdir" commit-tree "$tree" -p "$BASE_SHA" -m "WIP (taskpod): ${TASKPOD_TITLE}" \
    -m "Everything but the changes to .github/workflows, which GitHub refused." -m "Task: ${TASKPOD_TASK_ID}"
}

# clone_into <dir> <git clone args...>: one clone attempt into an empty <dir>.
clone_into() {
  local dir="$1"
  shift
  rm -rf "$dir"
  git_net clone --quiet "$@" "$dir" 2>&1
}

# has_result <log file>: true once the session has written its final `result` event.
has_result() {
  grep -q '"type":"result"' "$1" 2>/dev/null \
    && jq -R -e -n '[inputs | fromjson? | select(type == "object" and .type == "result")] | length > 0' \
         < "$1" > /dev/null 2>&1
}

# run_claude <log file> <prompt> [extra claude flags...]
# Runs one headless session. The full stream-json goes to the log file, readable lines to stdout.
#
# The prompt goes in on stdin, not as an argument: Linux caps one argument at 128 KiB
# (MAX_ARG_STRLEN), and a task prompt with its clarifications can be larger. The credential is
# read from the mounted token file through a file descriptor (CLAUDE_CODE_*_FILE_DESCRIPTOR), so
# it is not in the environment of the runner or of the processes the agent starts.
#
# The session is over once Claude Code writes its `result` event, but the process does not
# always exit then: a pending ScheduleWakeup or a background shell it started can keep it (or
# a child holding its stdout) alive until the Job deadline. So claude runs in its own process
# group; once a result is written and the log stays quiet for CLAUDE_EXIT_GRACE seconds, the
# whole group is stopped. Leftover background processes are stopped in any case.
run_claude() {
  local logfile="$1" prompt="$2" pid follower size last_size=-1 quiet_since=$SECONDS result_seen=""
  local token_file=/dev/null fd_env=()
  shift 2
  : > "$logfile"
  printf '%s' "$prompt" > "$logfile.prompt"
  if [ -n "$CLAUDE_TOKEN_FD_VAR" ]; then
    token_file="$CLAUDE_TOKEN_FILE"
    fd_env=("${CLAUDE_TOKEN_FD_VAR}=3")
  fi
  # Without job control a background child is not a group leader, so setsid execs claude in
  # place: $pid is claude, and also its process group id. (env execs too.)
  env "${fd_env[@]}" setsid claude -p \
    --output-format stream-json --verbose \
    --max-turns "$MAX_TURNS" \
    --dangerously-skip-permissions \
    "$@" \
    < "$logfile.prompt" > "$logfile" 2> "$logfile.stderr" 3< "$token_file" &
  pid=$!
  CLAUDE_PID=$pid
  CLAUDE_LOG_RUNNING="$logfile"
  tail -n +1 -f --pid="$pid" "$logfile" | jq -R -r --unbuffered -L "$LIB_DIR" -f "$LIB_DIR/condense.jq" &
  follower=$!

  while kill -0 "$pid" 2>/dev/null; do
    if [ -z "$result_seen" ] && [ -n "$SOFT_DEADLINE" ] && [ "$(date +%s)" -ge "$SOFT_DEADLINE" ]; then
      log "the task's time limit is near; stopping claude to save its work"
      TIMED_OUT=1
      break
    fi
    if [ -z "$result_seen" ] && ! check_disk; then
      break
    fi
    size="$(stat -c %s "$logfile" 2>/dev/null || echo 0)"
    if [ "$size" != "$last_size" ]; then
      last_size="$size"
      quiet_since=$SECONDS
      [ -n "$result_seen" ] || ! has_result "$logfile" || result_seen=1
    elif [ -n "$result_seen" ] && [ $((SECONDS - quiet_since)) -ge "$CLAUDE_EXIT_GRACE" ]; then
      log "claude did not exit ${CLAUDE_EXIT_GRACE}s after its result; stopping it"
      break
    fi
    sleep 1
  done

  kill -TERM -- "-$pid" 2>/dev/null || true
  for _ in 1 2 3 4 5; do
    kill -0 -- "-$pid" 2>/dev/null || break
    sleep 1
  done
  kill -KILL -- "-$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  wait "$follower" 2>/dev/null || true
  CLAUDE_PID=""
  CLAUDE_LOG_RUNNING=""
  add_usage "$logfile"
  return 0
}

# stop_claude: on SIGTERM, ends a session that is still running (its whole process group).
stop_claude() {
  [ -n "$CLAUDE_PID" ] || return 0
  kill -TERM -- "-$CLAUDE_PID" 2>/dev/null || true
  for _ in 1 2 3; do
    kill -0 -- "-$CLAUDE_PID" 2>/dev/null || return 0
    sleep 1
  done
  kill -KILL -- "-$CLAUDE_PID" 2>/dev/null || true
  sleep 0.2
}

# clear_stale_index_lock [dir]: removes the repository's index.lock (of the worktree in [dir])
# when no git process is running. A git command killed with the agent's process group leaves it
# behind, and every later `git add` or `git commit` then fails.
clear_stale_index_lock() {
  local lock comm
  lock="$(git -C "${1:-.}" rev-parse --path-format=absolute --git-path index.lock 2>/dev/null)" || return 0
  [ -e "$lock" ] || return 0
  for comm in /proc/[0-9]*/comm; do
    [ "$(cat "$comm" 2>/dev/null)" != git ] || { log "warning: ${lock} exists and git is running; leaving it"; return 0; }
  done
  rm -f "$lock" && log "removed a stale ${lock}"
}

# stage_all [dir]: `git add -A` that copes with Git repositories inside the working tree (a `git init`
# or a scaffolding tool, a cloned reference). Git refuses one without commits, and then stages
# nothing at all; one with commits becomes a link to a commit nobody else has. So a repository made
# here is added as plain files (its .git moves out of the tree), and a clone of another repository
# or a worktree is left out. When a file cannot be added, stages the others and returns 1.
stage_all() {
  local dir="${1:-.}" entry nested moved _
  local -a skip
  for _ in 1 2 3 4 5; do  # a nested repository can hold another one
    moved=""
    skip=()
    while IFS= read -r -d '' entry; do  # only repositories are listed with a slash at the end
      nested="$dir/$entry"
      [[ "$entry" == */ ]] && [ -e "${nested}.git" ] || continue
      if [ -d "${nested}.git" ] \
          && { ! git -C "$nested" rev-parse -q --verify HEAD > /dev/null 2>&1 || [ -z "$(git -C "$nested" remote 2>/dev/null)" ]; } \
          && mv "${nested}.git" "$(mktemp -d "$WORKDIR/nested-git.XXXXXX")/" 2>/dev/null; then
        log "adding the files of the Git repository inside the working tree: ${entry}"
        moved=1
      else
        log "warning: leaving out ${entry}: it is a clone or a worktree of a Git repository"
        skip+=(":(top,literal,exclude)${entry%/}")
      fi
    done < <(git -C "$dir" ls-files --others --exclude-standard -z 2>/dev/null)
    [ -n "$moved" ] || break
  done
  git -C "$dir" add -A -- . "${skip[@]}" && return 0
  log "warning: git add failed; adding what can be added"
  git -C "$dir" add -A --ignore-errors -- . "${skip[@]}"
  return 1
}

# save_partial <reason> [push timeout]: after a failed or stopped run, commits whatever is in the
# working tree as a clearly labelled WIP commit and pushes it to TASKPOD_WORK_BRANCH, and to no
# other branch. Opens no pull request. Sets PARTIAL_BRANCH and PARTIAL_COMMIT once the remote
# work branch holds the work. Best effort: never fails the runner. Runs at most once.
save_partial() {
  local reason="$1" push_timeout="${2:-120}" head origin_head origin_dir
  [ -n "$SAVE_ENABLED" ] || return 0
  SAVE_ENABLED=""
  if [ "${TASKPOD_SAVE_PARTIAL:-1}" = 0 ]; then
    log "not saving partial work (a revision: the work branch is an open pull request)"
    return 0
  fi
  cd "$REPO_DIR" 2>/dev/null || return 0
  if [ "$TASKPOD_WORK_BRANCH" = "$TASKPOD_BASE_BRANCH" ]; then
    log "warning: not saving partial work: the work branch is the base branch"
    return 0
  fi
  clear_stale_index_lock
  stage_all 2>&1 || true
  if ! git diff --cached --quiet 2>/dev/null; then
    # No hooks: a project's commit hooks must not reject unfinished work.
    if ! git -c core.hooksPath=/dev/null commit --quiet --no-verify -m "WIP (taskpod): ${TASKPOD_TITLE}" \
         -m "Unfinished work, saved automatically after the run stopped (${reason}). No pull request was opened." \
         -m "Task: ${TASKPOD_TASK_ID}" > /dev/null 2>&1; then
      log "warning: the partial work could not be committed"
      return 0
    fi
  fi
  head="$(git rev-parse HEAD 2>/dev/null)" || return 0
  origin_dir="${WAVEWORK_ORIGIN:-${LOCAL_ORIGIN:-}}"
  if [ -n "$origin_dir" ]; then
    # wavework (and a local-origin factory) pushes finished work to its local origin; keep that too.
    git fetch --quiet origin > /dev/null 2>&1 || true
    origin_head="$(git rev-parse -q --verify "refs/remotes/origin/${TASKPOD_BASE_BRANCH}" 2>/dev/null || true)"
    if [ -n "$origin_head" ] && ! git merge-base --is-ancestor "$origin_head" "$head" 2>/dev/null; then
      if git merge-base --is-ancestor "$head" "$origin_head" 2>/dev/null; then
        head="$origin_head"
      elif git -c core.hooksPath=/dev/null merge --quiet --no-edit --no-verify "$origin_head" > /dev/null 2>&1; then
        head="$(git rev-parse HEAD)"
      else
        git merge --abort > /dev/null 2>&1 || true
        log "warning: the pushed waves and the working tree diverged; saving the working tree only"
      fi
    fi
  fi
  # wavework and factories may work in git worktrees of their own: keep that work too.
  if [ -n "$origin_dir" ] || [ "$PIPELINE" = factory ]; then
    save_worktrees
  fi
  if [ "$head" = "$BASE_SHA" ]; then
    log "no new partial work to save"  # a continued run's earlier work stays on its branch
    return 0
  fi
  log "saving partial work: pushing ${head} to ${TASKPOD_WORK_BRANCH} (no pull request)"
  if retry timeout "$push_timeout" git push --quiet --no-verify "$REMOTE_URL" "${head}:refs/heads/${TASKPOD_WORK_BRANCH}" 2>&1; then
    PARTIAL_BRANCH="$TASKPOD_WORK_BRANCH"
    PARTIAL_COMMIT="$head"
    log "partial work pushed to ${TASKPOD_WORK_BRANCH} (${head})"
  else
    log "warning: pushing the partial work failed"
  fi
}

# holds_unpushed_work [commits]: whether the clone or one of its worktrees holds work that did not
# reach the local origin: commits that change files, or uncommitted files (not looked at with
# `commits`). Beads' own files do not count.
holds_unpushed_work() {
  local wt
  while IFS= read -r wt; do
    [ -d "$wt" ] || continue
    if [ "${1:-}" != commits ] \
        && [ -n "$(git -C "$wt" status --porcelain -- . ':(top,exclude).beads' 2>/dev/null)" ]; then
      return 0
    fi
    git -C "$wt" merge-base --is-ancestor HEAD "$BASE_SHA" 2>/dev/null && continue
    git -C "$wt" diff --quiet "$BASE_SHA" HEAD -- . ':(top,exclude).beads' 2>/dev/null || return 0
  done < <(git -C "$REPO_DIR" worktree list --porcelain 2>/dev/null | sed -n 's/^worktree //p')
  return 1
}

# save_worktrees: part of save_partial. wavework builds an epic in its own git worktree (outside
# $REPO_DIR, on an epic branch) and pushes it to the local origin only once the whole epic is
# done, so a run that stops during an epic has its commits there. Commits what each worktree has
# uncommitted, then merges each worktree's HEAD into $head (usually a fast-forward: the epic
# branch is built on the local origin's base). Runs in $REPO_DIR and updates $head.
save_worktrees() {
  local wt wt_head
  [ "$(git rev-parse HEAD 2>/dev/null)" = "$head" ] || git reset --quiet --hard "$head" > /dev/null 2>&1 || return 0
  while IFS= read -r wt; do
    [ -d "$wt" ] && [ "$wt" != "$REPO_DIR" ] || continue
    # A rebase or merge in progress: go back to the branch's last commit; its commits stay.
    git -C "$wt" rebase --abort > /dev/null 2>&1 || true
    git -C "$wt" merge --abort > /dev/null 2>&1 || true
    clear_stale_index_lock "$wt"
    stage_all "$wt" 2>&1 || true
    if ! git -C "$wt" diff --cached --quiet 2>/dev/null; then
      git -C "$wt" -c core.hooksPath=/dev/null commit --quiet --no-verify -m "WIP (taskpod): ${TASKPOD_TITLE}" \
        -m "Unfinished work in ${wt##*/}, saved automatically after the run stopped. No pull request was opened." \
        -m "Task: ${TASKPOD_TASK_ID}" > /dev/null 2>&1 || log "warning: the work in ${wt##*/} could not be committed"
    fi
    wt_head="$(git -C "$wt" rev-parse -q --verify HEAD 2>/dev/null)" || continue
    git merge-base --is-ancestor "$wt_head" "$head" 2>/dev/null && continue
    if git -c core.hooksPath=/dev/null merge --quiet --no-edit --no-verify "$wt_head" > /dev/null 2>&1; then
      head="$(git rev-parse HEAD)"
      log "keeping the unfinished work in ${wt##*/} ($(git -C "$wt" rev-parse --abbrev-ref HEAD 2>/dev/null))"
    else
      git merge --abort > /dev/null 2>&1 || true
      log "warning: the work in ${wt##*/} conflicts with the rest; not saved"
    fi
  done < <(git worktree list --porcelain 2>/dev/null | sed -n 's/^worktree //p')
}

# fail_with_partial <result> <summary>: saves partial work, then finishes with the result. The
# result is written first, so it survives even if the pod is killed during the push.
fail_with_partial() {
  trap - ERR
  write_result "$1" "" "$2"
  trap '' TERM  # a SIGTERM now must not interrupt the save; the kubelet's SIGKILL still ends it
  save_partial "$1"
  finish "$1" "$PARTIAL_COMMIT" "$2"
}

# SIGTERM: the Job deadline, a cancel or a node drain deletes the pod. bash runs this handler as
# soon as the current foreground command ends (run_claude waits in 1-second steps, other long steps
# are `interruptible`). Within the termination grace period: stop claude, save partial work with
# one short push attempt, finish. A final result (RESULT_FINAL) stays as it is.
on_term() {
  trap '' TERM
  [ -z "$BG_PID" ] || kill -TERM "$BG_PID" 2>/dev/null || true  # `timeout` passes it on
  if [ -n "$RESULT_FINAL" ]; then
    log "received SIGTERM; the result is written already"
    [ "$RESULT_FINAL" = ok ] && exit 0 || exit 1
  fi
  local code=error summary="The runner was stopped (SIGTERM) before it finished"
  if [ -n "$SOFT_DEADLINE" ] && [ "$(date +%s)" -ge $((TASKPOD_DEADLINE - 30)) ]; then
    code=timeout
    summary="The task reached its time limit"
  fi
  log "received SIGTERM; stopping"
  # The session in progress has no result event yet: its figures are estimated (usage.jq).
  [ -z "$CLAUDE_LOG_RUNNING" ] || add_usage "$CLAUDE_LOG_RUNNING"
  CLAUDE_LOG_RUNNING=""
  write_result "$code" "" "$summary"
  stop_claude
  RETRY_ATTEMPTS=1 save_partial "stopped" "$TERM_PUSH_TIMEOUT"
  finish "$code" "$PARTIAL_COMMIT" "$summary"
}
trap on_term TERM

# classify <log file>: sets CODE and SUMMARY from the session's final events (result.jq).
# On any result other than ok, writes the final result / limit / retry events (no message
# content) to stdout, so every failure leaves a real sample (DECISIONS.md: plan_limit).
classify() {
  local logfile="$1" out
  if [ -n "$TIMED_OUT" ]; then
    CODE=timeout
    SUMMARY="Stopped at the task's time limit before Claude Code finished"
    return 0
  fi
  if [ -n "$DISK_FULL" ]; then
    CODE=disk_limit
    SUMMARY="$DISK_FULL"
    return 0
  fi
  out="$(jq -nR -r -f "$LIB_DIR/result.jq" < "$logfile" 2>/dev/null || true)"
  CODE="$(printf '%s\n' "$out" | head -n 1)"
  SUMMARY="$(printf '%s\n' "$out" | tail -n +2)"
  CODE="${CODE:-error}"
  if [ "$CODE" = "plan_limit" ]; then
    RESETS_AT="$(jq -nR -f "$LIB_DIR/resets.jq" < "$logfile" 2>/dev/null | head -n 1 || true)"
    [ -z "$RESETS_AT" ] || log "plan limit resets at $(date -u -d "@$RESETS_AT" '+%Y-%m-%d %H:%M UTC' 2>/dev/null || echo "$RESETS_AT")"
  fi
  if [ "$CODE" != "ok" ]; then
    jq -R -c 'fromjson? | select(.type == "result" or .type == "rate_limit_event"
               or (.type == "system" and .subtype == "api_retry"))
              | del(.usage, .modelUsage, .model_usage_since_last_result, .subagent_stats, .permission_denials)' \
      < "$logfile" | tail -n 5 | sed 's/^/[taskpod] claude event: /' || true
    if [ "$CODE" = "error" ] && [ -z "$SUMMARY" ] && [ -s "$logfile.stderr" ]; then
      SUMMARY="$(tail -c 1000 "$logfile.stderr")"
    fi
  fi
}

# An unexpected failure. Once an agent may have changed the working tree (SAVE_ENABLED, until
# its work is pushed), keep that work on the work branch as for any other failed run.
on_err() {
  local summary="entrypoint failed unexpectedly at line $1"
  [ -z "$SAVE_ENABLED" ] || fail_with_partial error "$summary"
  finish error "" "$summary"
}
trap 'on_err $LINENO' ERR

if [ "$(id -u)" = "0" ]; then
  finish error "" "The runner must not run as root"
fi
for var in TASKPOD_REPO TASKPOD_GIT_HOST TASKPOD_BASE_BRANCH TASKPOD_WORK_BRANCH TASKPOD_TITLE TASKPOD_TASK_ID; do
  [ -n "${!var:-}" ] || finish error "" "$var is not set"
done
# Exactly one credential (BUILD_SPEC 10.2): with both set, Claude Code uses ANTHROPIC_API_KEY.
# The orchestrator mounts the credential as a file (CLAUDE_TOKEN_FILE); claude reads it through a
# file descriptor. An environment variable (older orchestrators, local runs) is used as is.
has_token_file() { [ -r "$CLAUDE_TOKEN_FILE" ] && [ -s "$CLAUDE_TOKEN_FILE" ]; }
case "${TASKPOD_MODEL_AUTH:-subscription}" in
  subscription)
    [ -z "${ANTHROPIC_API_KEY:-}" ] || finish error "" "ANTHROPIC_API_KEY must not be set in subscription mode"
    if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
      has_token_file || finish token_rejected "" "No Claude token was given to the runner"
      CLAUDE_TOKEN_FD_VAR=CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR
    fi ;;
  api_key)
    [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || finish error "" "CLAUDE_CODE_OAUTH_TOKEN must not be set in api_key mode"
    if [ -z "${ANTHROPIC_API_KEY:-}" ]; then
      has_token_file || finish token_rejected "" "No API key was given to the runner"
      CLAUDE_TOKEN_FD_VAR=CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR
    fi ;;
  *) finish error "" "Unknown model auth: ${TASKPOD_MODEL_AUTH}" ;;
esac
unset CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR

# 1. Git identity and a credential helper that reads the token file on every call, so the
#    orchestrator's refreshed token is picked up. The token never enters a URL or git config.
git config --global user.name "${TASKPOD_GIT_AUTHOR_NAME:-Taskpod}"
git config --global user.email "${TASKPOD_GIT_AUTHOR_EMAIL:-taskpod@users.noreply.github.com}"
git config --global init.defaultBranch main
git config --global http.lowSpeedLimit 1
git config --global http.lowSpeedTime "$GIT_STALL_SECONDS"
git config --global credential."https://${TASKPOD_GIT_HOST}".helper \
  "!f() { test \"\$1\" = get || exit 0; echo username=x-access-token; printf 'password=%s\n' \"\$(cat '$GIT_TOKEN_FILE')\"; }; f"

# Throwaway PostgreSQL 16 with PostGIS for the project's tests, on 127.0.0.1 only, gone with the
# pod. Trust auth. A custom image without it, or a failed start, only logs a warning.
# Settings for tests, not durability (PostgreSQL docs "Non-Durable Settings"), and small WAL: the
# data counts against the pod's ephemeral-storage limit (DECISIONS.md "Backend tests in the
# sandbox"). wal_level=minimal needs max_wal_senders=0. temp_file_limit cancels a runaway query.
# Variables set through sandbox.env / sandbox.repoEnv (e.g. DATABASE_URL) win over these defaults.
# SANDBOX_NOTE tells the agent about the database; the pipelines put it into their instructions.
SANDBOX_NOTE="There is no Docker in this sandbox and it cannot be installed or started, so \
Testcontainers and docker compose do not work here; do not try."
start_postgres() {
  local bin=/usr/lib/postgresql/16/bin data="$WORKDIR/postgres"
  [ -x "$bin/initdb" ] || return 0
  mkdir -p "$data"
  if "$bin/initdb" -D "$data/data" -U taskpod --auth=trust -E UTF8 --locale=C.UTF-8 > "$data/initdb.log" 2>&1 \
     && "$bin/pg_ctl" -D "$data/data" -l "$data/server.log" -w -t 60 start \
          -o "-c listen_addresses=127.0.0.1 -p 5432 -k $data -c fsync=off -c synchronous_commit=off \
              -c full_page_writes=off -c dynamic_shared_memory_type=mmap \
              -c wal_level=minimal -c max_wal_senders=0 -c max_wal_size=256MB -c min_wal_size=32MB \
              -c temp_file_limit=2GB" > /dev/null 2>&1; then
    export TASKPOD_POSTGRES_URL="postgresql://taskpod@127.0.0.1:5432/postgres"
    export TASKPOD_POSTGRES_JDBC_URL="jdbc:postgresql://127.0.0.1:5432/postgres?user=taskpod"
    export PGHOST="${PGHOST:-127.0.0.1}" PGPORT="${PGPORT:-5432}" PGUSER="${PGUSER:-taskpod}" \
      PGDATABASE="${PGDATABASE:-postgres}" DATABASE_URL="${DATABASE_URL:-$TASKPOD_POSTGRES_URL}"
    log "test database ready: $TASKPOD_POSTGRES_URL (PostgreSQL 16 with PostGIS)"
    SANDBOX_NOTE="A throwaway PostgreSQL 16 server with PostGIS runs on 127.0.0.1:5432 (user \
taskpod, no password needed, database postgres; you may create more databases). Its URL is in \
\$TASKPOD_POSTGRES_URL (also \$DATABASE_URL unless set otherwise), the JDBC URL in \
\$TASKPOD_POSTGRES_JDBC_URL, and PGHOST, PGPORT, PGUSER and PGDATABASE are set, so psql works \
as is. Its data counts against this sandbox's disk limit: drop large databases you no longer \
need. ${SANDBOX_NOTE} Run tests that would start a database container against this server \
instead, through the project's own switch for an external database if it has one (look in its \
README, test configuration and CI). If it has none, do not rework the project's test setup \
unless the task asks for it; run what you can and name the tests you could not run in your \
summary."
  else
    log "warning: the test database did not start; see $data"
    tail -n 5 "$data/initdb.log" "$data/server.log" 2>/dev/null | sed 's/^/[taskpod]   /' || true
    SANDBOX_NOTE="${SANDBOX_NOTE} There is no test database in this sandbox either."
  fi
}
# Maven and Gradle do not read HTTPS_PROXY, so a Java build could not download dependencies through
# the egress proxy. Write it into their user config, unless the image already has one. The proxy
# needs no credentials. The test database on 127.0.0.1 stays direct.
configure_jvm_proxy() {
  local hostport host port
  [ -n "${HTTPS_PROXY:-}" ] || return 0
  hostport="${HTTPS_PROXY#*://}"
  hostport="${hostport%%/*}"
  host="${hostport%:*}"
  port="${hostport##*:}"
  [ "$host" != "$hostport" ] || port=80
  if [ ! -e "$HOME/.m2/settings.xml" ]; then
    mkdir -p "$HOME/.m2"
    cat > "$HOME/.m2/settings.xml" <<EOF
<settings>
  <proxies>
    <proxy><id>taskpod-https</id><active>true</active><protocol>https</protocol><host>${host}</host><port>${port}</port><nonProxyHosts>localhost|127.0.0.1</nonProxyHosts></proxy>
    <proxy><id>taskpod-http</id><active>true</active><protocol>http</protocol><host>${host}</host><port>${port}</port><nonProxyHosts>localhost|127.0.0.1</nonProxyHosts></proxy>
  </proxies>
</settings>
EOF
  fi
  if [ ! -e "$HOME/.gradle/gradle.properties" ]; then
    mkdir -p "$HOME/.gradle"
    printf 'systemProp.%s.proxyHost=%s\nsystemProp.%s.proxyPort=%s\nsystemProp.%s.nonProxyHosts=localhost|127.0.0.1\n' \
      https "$host" https "$port" https http "$host" http "$port" http > "$HOME/.gradle/gradle.properties"
  fi
}

# The extra variables an installation sets for this repository's tests (orchestrator, sandbox.env).
sandbox_extra_env_note() {
  [ -n "${TASKPOD_EXTRA_ENV:-}" ] || return 0
  SANDBOX_NOTE="${SANDBOX_NOTE} The installation sets these environment variables for this \
repository, usually for its tests: ${TASKPOD_EXTRA_ENV//,/, }."
}
# Per-repository setup (BUILD_SPEC 10.3): the repository's own TASKPOD_SETUP_SCRIPT
# (.taskpod/setup.sh), run with bash in the repository after the clone and before the agent, at
# most TASKPOD_SETUP_TIMEOUT_SECONDS. Its failure does not fail the task: SETUP_NOTE tells the
# agent. New untracked files it leaves (dependencies, caches) are excluded from the commit through
# .git/info/exclude (exclude_untracked); it should write only ignored files anyway. It may leave
# background processes running (a server the tests need).
SETUP_SCRIPT="${TASKPOD_SETUP_SCRIPT:-.taskpod/setup.sh}"
SETUP_TIMEOUT="${TASKPOD_SETUP_TIMEOUT_SECONDS:-900}"
SETUP_NOTE=""
run_setup() {
  local out="$WORKDIR/setup.log" code=0 changed before follower
  note_unsupported
  [ -f "$SETUP_SCRIPT" ] || return 0
  before="$(git -c core.quotePath=false diff --name-only | sort -u)"  # a merge fix: the conflicted files
  step setup "Run ${SETUP_SCRIPT}"
  log "running ${SETUP_SCRIPT} (at most ${SETUP_TIMEOUT}s)"
  # Into a file, not a pipe: a background process it leaves would keep a pipe open and hang the run.
  : > "$out"  # tail may start first
  timeout --kill-after=10 "$SETUP_TIMEOUT" bash "$SETUP_SCRIPT" < /dev/null > "$out" 2>&1 &
  BG_PID=$!
  tail -n +1 -f --pid="$BG_PID" "$out" &
  follower=$!
  wait "$BG_PID" || code=$?
  BG_PID=""
  wait "$follower" 2>/dev/null || true
  exclude_untracked
  changed="$(comm -13 <(printf '%s\n' "$before") <(git -c core.quotePath=false diff --name-only | sort -u) \
    | head -n 20 | tr '\n' ' ')"
  if [ "$code" = 0 ]; then
    log "${SETUP_SCRIPT} finished"
    SETUP_NOTE="${SETUP_NOTE:+${SETUP_NOTE} }The repository's setup script ${SETUP_SCRIPT} ran before you started (its output is in ${out})."
  else
    if [ "$code" = 124 ]; then
      log "warning: ${SETUP_SCRIPT} was stopped after ${SETUP_TIMEOUT}s"
    else
      log "warning: ${SETUP_SCRIPT} failed with exit code ${code}"
    fi
    SETUP_NOTE="${SETUP_NOTE:+${SETUP_NOTE} }The repository's setup script ${SETUP_SCRIPT} failed (exit code ${code}; 124 means it \
hit its time limit), so dependencies may be missing. Its output is in ${out}; its last lines: \
$(tail -n 15 "$out" | tr '\n' ' ' | cut -c1-1500)"
  fi
  if [ -n "$changed" ]; then
    log "warning: ${SETUP_SCRIPT} changed tracked files: ${changed}"
    SETUP_NOTE="${SETUP_NOTE} It changed these tracked files, which will be part of your change unless you \
restore them: ${changed}"
  fi
  if [ "${#EXCLUDED_DIRS[@]}" -gt 0 ]; then
    log "not committing anything in these directories, which ${SETUP_SCRIPT} created: ${EXCLUDED_DIRS[*]}"
    SETUP_NOTE="${SETUP_NOTE} It created these directories, and nothing in them will be part of your \
change, new files included: ${EXCLUDED_DIRS[*]:0:20}"
  fi
}

# exclude_untracked: writes every untracked file to .git/info/exclude, one by one, so that a file the
# agent later adds beside them is committed. Directories of dependencies, caches and build output,
# where later new files are no source files either, and directories with more than 500 files are
# excluded as a whole (EXCLUDED_DIRS).
EXCLUDED_DIRS=()
exclude_untracked() {
  local entry file dir prefix part
  local -a files
  local -A seen
  while IFS= read -r -d '' entry; do  # a wholly untracked directory is one entry, with a slash at the end
    files=("$entry")
    if [[ "$entry" == */ ]] && ! generated_dir "$entry"; then
      files=()
      seen=()
      while IFS= read -r -d '' file; do
        # Cut at the first directory of generated files on the way.
        prefix="$entry"
        dir="${file#"$entry"}"
        while [[ "$dir" == */* ]]; do
          part="${dir%%/*}"
          prefix+="${part}/"
          dir="${dir#*/}"
          if generated_dir "$prefix"; then file="$prefix"; break; fi
        done
        [ -z "${seen["$file"]:-}" ] || continue
        seen["$file"]=1
        files+=("$file")
        [ "${#files[@]}" -le 500 ] || { files=("$entry"); break; }
      done < <(git ls-files --others --exclude-standard -z -- ":(top,literal)${entry%/}")
    fi
    for file in "${files[@]}"; do
      [[ "$file" != */ ]] || EXCLUDED_DIRS+=("$file")
      exclude_pattern "$file" >> .git/info/exclude
    done
  done < <(git ls-files --others --exclude-standard --directory --no-empty-directory -z)
}

generated_dir() {  # generated_dir <path>/: whether the name is one of dependencies, caches or build output
  local name="${1%/}"
  case "${name##*/}" in
    node_modules | bower_components | vendor | deps | .venv | venv | .tox | __pycache__ | *.egg-info \
      | .cache | .*_cache | .gradle | .m2 | .pnpm-store | .yarn | .next | target | build | dist) return 0 ;;
  esac
  return 1
}

exclude_pattern() {  # exclude_pattern <path>: the ignore pattern that matches exactly this path
  local p="$1"
  p="${p//\\/\\\\}"
  p="${p//\*/\\*}"
  p="${p//\?/\\?}"
  p="${p//\[/\\[}"
  p="${p//[$'\n\r']/?}"  # cannot be written in the file
  [[ "$p" != *" " ]] || p="${p% }\\ "
  printf '/%s\n' "$p"
}

# note_unsupported: Git LFS and submodules are not supported (README "Limits"). Says so in the log and,
# through SETUP_NOTE, to the agent, when the repository uses one of them.
note_unsupported() {
  if [ -z "$(git config --get filter.lfs.clean)" ] \
      && git grep -q -E '(^|[[:space:]])filter=lfs([[:space:]]|$)' -- ':(top,glob)**/.gitattributes' 2>/dev/null; then
    log "warning: this repository uses Git LFS, which this sandbox does not support: LFS files are only pointers here, and new or changed ones would be committed as ordinary files"
    SETUP_NOTE="This repository uses Git LFS, but the sandbox has no git-lfs: files tracked by LFS are \
small pointer files here, so tests that need their content cannot run. Do not add, change or replace \
files that match an LFS pattern in .gitattributes: they would be committed as ordinary files. If the \
task needs that, leave those files alone and say so in your summary."
  fi
  if grep -q '^160000 ' < <(git ls-files --stage); then
    log "warning: this repository has submodules, which this sandbox does not support: their directories are empty"
    SETUP_NOTE="${SETUP_NOTE:+${SETUP_NOTE} }This repository has Git submodules. They are not checked \
out and cannot be fetched here, so their directories are empty; do not put files into them. Name what \
you could not build or test because of that in your summary."
  fi
}

# ---- scope pipeline: one agent turn of a scoping chat (BUILD_SPEC 15.1) ----
# Read-only: the Git token can only read, the edit tools are disabled and nothing is pushed.
# The prompt file holds the whole conversation; the agent ends with a TASKPOD_SCOPE line,
# which the orchestrator reads from the pod log.
run_scope() {
  local marker
  step clone "Clone ${TASKPOD_REPO} (${TASKPOD_BASE_BRANCH})"
  log "cloning ${TASKPOD_REPO} (${TASKPOD_BASE_BRANCH}) to scope a task"
  if ! retry clone_into "$REPO_DIR" --depth 50 --single-branch --branch "$TASKPOD_BASE_BRANCH" "$REMOTE_URL"; then
    finish clone_failed "" "git clone of ${TASKPOD_REPO} branch ${TASKPOD_BASE_BRANCH} failed"
  fi
  cd "$REPO_DIR" || finish clone_failed "" "clone directory missing"
  step answer "Answer"
  run_claude "$WORKDIR/scope.jsonl" "$(cat "$PROMPT_FILE")" \
    --disallowedTools "Edit,Write,NotebookEdit,AskUserQuestion"
  classify "$WORKDIR/scope.jsonl"
  [ "$CODE" = "ok" ] || finish "$CODE" "" "$SUMMARY"
  marker="$(printf '%s\n' "$SUMMARY" | grep -E '^`?TASKPOD_SCOPE ' | tail -n 1 | sed -e 's/^`//' -e 's/`[[:space:]]*$//' || true)"
  [ -z "$marker" ] || echo "$marker"
  finish ok "" "$SUMMARY"
}

# Where the work starts. Commits on top of it are pushed as TASKPOD_WORK_BRANCH, never force-pushed.
START_BRANCH="${TASKPOD_CONTINUE_BRANCH:-$TASKPOD_BASE_BRANCH}"

# Scoping is read-only and runs no tests, so it gets no database.
[ "$PIPELINE" = scope ] || start_postgres
sandbox_extra_env_note
configure_jvm_proxy

case "$PIPELINE" in
  plain) ;;
  wavework)
    # shellcheck source=wavework.sh
    . "$LIB_DIR/wavework.sh"
    run_wavework
    ;;  # run_wavework always finishes
  factory)
    # shellcheck source=factory.sh
    . "$LIB_DIR/factory.sh"
    run_factory_pipeline
    ;;  # run_factory_pipeline always finishes
  scope) run_scope ;;  # run_scope always finishes
  *) finish error "" "Unknown pipeline: $PIPELINE" ;;
esac

# ---- plain pipeline ----

# 2. Clone and create the work branch: from the base branch, or from TASKPOD_CONTINUE_BRANCH
#    when this attempt continues earlier work (a revision continues its pull request's branch).
step clone "Clone ${TASKPOD_REPO} (${START_BRANCH})"
log "cloning ${TASKPOD_REPO} (${START_BRANCH})"
if ! retry clone_into "$REPO_DIR" --branch "$START_BRANCH" "$REMOTE_URL"; then
  finish clone_failed "" "git clone of ${TASKPOD_REPO} branch ${START_BRANCH} failed"
fi
cd "$REPO_DIR" || finish clone_failed "" "clone directory missing"
git checkout --quiet -B "$TASKPOD_WORK_BRANCH"
BASE_SHA="$(git rev-parse HEAD)"

# 2b. A merge fix (TASKPOD_MERGE_BASE, BUILD_SPEC 9 "Merge"): merge the base branch into the pull
#     request's branch. A clean merge needs no agent; conflicts are left for Claude Code to resolve.
#     Merged, not rebased: the branch is pushed without force.
RUN_AGENT=1
MERGE_CONFLICTS=()
if [ "${TASKPOD_MERGE_BASE:-}" = "1" ]; then
  step merge "Merge ${TASKPOD_BASE_BRANCH} into ${TASKPOD_WORK_BRANCH}"
  if ! retry git_net fetch --quiet origin \
      "+refs/heads/${TASKPOD_BASE_BRANCH}:refs/remotes/origin/${TASKPOD_BASE_BRANCH}" 2>&1; then
    finish clone_failed "" "git fetch of ${TASKPOD_BASE_BRANCH} failed"
  fi
  if git merge --no-ff --no-edit "origin/${TASKPOD_BASE_BRANCH}" 2>&1; then
    log "merged ${TASKPOD_BASE_BRANCH} without conflicts"
    RUN_AGENT=""
    SUMMARY="Merged ${TASKPOD_BASE_BRANCH} into ${TASKPOD_WORK_BRANCH} without conflicts."
  else
    mapfile -d '' -t MERGE_CONFLICTS < <(git diff -z --name-only --diff-filter=U)
    [ "${#MERGE_CONFLICTS[@]}" -gt 0 ] || finish error "" "git merge of ${TASKPOD_BASE_BRANCH} failed without conflicts"
    log "conflicts in: ${MERGE_CONFLICTS[*]}"
  fi
fi

if [ -n "$RUN_AGENT" ]; then
run_setup
[ -z "$SETUP_NOTE" ] || SANDBOX_NOTE="${SANDBOX_NOTE} ${SETUP_NOTE}"
# 3. Run Claude Code headless. Fixed instructions wrap the task text.
TASK_PROMPT="$(
  cat <<'EOF'
You are working on a task in a cloned Git repository, in a sandbox with no human available.
Rules:
- Work only inside the current repository directory.
- Do not run `git push`, do not create branches, and do not open pull requests. The change is
  committed and pushed for you after you finish.
- If the project has tests, run the relevant ones and make them pass.
- For browser tests, download the browser of the project's Playwright version first, for example
  `npx playwright install chromium` (without --with-deps: the system libraries are installed).
- Finish with a short summary of what you changed and why.

EOF
  printf 'The sandbox: %s\n\nThe task:\n\n' "$SANDBOX_NOTE"
  cat "$PROMPT_FILE"
)"

step claude "Run Claude Code"
log "running claude (max turns ${MAX_TURNS})"
CLAUDE_LOG="$WORKDIR/claude.jsonl"
SAVE_ENABLED=1
run_claude "$CLAUDE_LOG" "$TASK_PROMPT"
classify "$CLAUDE_LOG"
# Any failure from here on keeps the agent's work on the work branch (plan_limit, max_turns,
# timeout), and so does an unexpected failure (on_err) or a SIGTERM before the push below is done.
[ "$CODE" = "ok" ] || fail_with_partial "$CODE" "$SUMMARY"
fi

if [ "${#MERGE_CONFLICTS[@]}" -gt 0 ]; then
  # Every conflict resolved, and the merge concluded (the agent may have committed it already).
  left=""
  for f in "${MERGE_CONFLICTS[@]}"; do
    if [ -f "$f" ]; then
      code=0
      grep -qE '^(<<<<<<<|>>>>>>>)( |$)' -- "$f" || code=$?
      [ "$code" = 1 ] || left="${left} ${f}"  # found, or not readable
    elif [ -d "$f" ] && [ -n "$(git ls-files --unmerged -- ":(top,literal)$f")" ]; then
      left="${left} ${f}"  # a submodule, or a directory in place of the file
    fi
  done
  [ -z "$left" ] || finish merge_conflicts "" "Conflict markers are left in:${left}"
  if git rev-parse -q --verify MERGE_HEAD > /dev/null; then
    clear_stale_index_lock
    stage_all || finish merge_conflicts "" "Concluding the merge failed"
    git -c core.hooksPath=/dev/null commit --quiet --no-edit --no-verify || finish merge_conflicts "" "Concluding the merge failed"
  fi
fi
if [ "${TASKPOD_MERGE_BASE:-}" = "1" ] \
    && ! git merge-base --is-ancestor "origin/${TASKPOD_BASE_BRANCH}" HEAD; then
  finish merge_conflicts "" "${TASKPOD_BASE_BRANCH} was not merged into ${TASKPOD_WORK_BRANCH}"
fi

step push "Commit and push ${TASKPOD_WORK_BRANCH}"
# 4. Anything to commit? The agent may have committed despite the instructions; keep that.
#    A killed git command may have left index.lock behind.
clear_stale_index_lock
stage_all  # when it fails, on_err saves what was staged as partial work
if git diff --cached --quiet && [ "$(git rev-parse HEAD)" = "$BASE_SHA" ]; then
  finish no_changes "" "$SUMMARY"
fi

# 5. Commit and push the work branch only, without the project's Git hooks (husky and the like;
#    core.hooksPath also covers prepare-commit-msg, which --no-verify leaves on): their checks
#    ran, if at all, while the agent worked, and one that fails here, or needs a tool the
#    sandbox lacks, must not cost the whole run.
if ! git diff --cached --quiet; then
  git -c core.hooksPath=/dev/null commit --quiet --no-verify -m "$TASKPOD_TITLE" -m "Task: $TASKPOD_TASK_ID"
fi
COMMIT="$(git rev-parse HEAD)"
log "pushing ${TASKPOD_WORK_BRANCH} (${COMMIT})"
publish_work "$REPO_DIR" "$COMMIT"  # finishes with push_failed when GitHub refuses the push
SAVE_ENABLED=""

# 6. Result.
finish ok "$PUSHED" "$SUMMARY"
