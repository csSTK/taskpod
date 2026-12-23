# shellcheck shell=bash
# Factory pipelines (docs/factories.md), sourced by entrypoint.sh.
#
# A factory is a package: a manifest (factory.json) and, optionally, a script (factory.sh). The
# manifest comes from TASKPOD_FACTORY_MANIFEST (inline in the Helm values) or from the package
# directory $FACTORY_ROOT/<name>/factory.json in the image. Without a script, the runner works
# through the manifest's steps (factory_default_run); a script defines `run_factory` and can use
# the helpers below and the entrypoint's (step, log, run_claude, classify, finish,
# fail_with_partial, run_setup, publish_work).
#
# Git modes:
#   working-tree  (default) the factory works in the clone; its commits and what it leaves
#                 uncommitted are pushed as the work branch.
#   local-origin  `origin` is a local bare copy of the repository: the factory pushes to
#                 origin/<base branch> as on a developer's machine (as wavework does), and what
#                 reaches it is pushed as the work branch.
# Taskpod alone pushes to GitHub, and only the work branch.

FACTORY_ROOT="${TASKPOD_FACTORY_ROOT:-$LIB_DIR/factories}"
FACTORY_NAME="${TASKPOD_FACTORY:-}"
FACTORY_DIR=""       # the package directory, when the factory is installed in the image
FACTORY_MANIFEST=""  # the manifest, as compact JSON
FACTORY_GIT_MODE=""
FACTORY_ORIGIN=""    # local-origin mode: the bare copy, $WORKDIR/origin.git
FACTORY_OUTPUTS='{}' # step id -> its TASKPOD_OUTPUT value
FACTORY_SUMMARIES="" # each step's summary, for the result
FACTORY_SESSIONS=0
SUMMARY="${SUMMARY:-}"  # the last step's summary (classify); empty before any step

FACTORY_PROMPT="This is an unattended run: no human can answer and AskUserQuestion is not \
available. Wherever a skill says to ask the user, take its default option. Wherever it says to \
stop and report, stop and report. Background commands are not available: never end your turn to \
wait for something, run it in the foreground. Never push to a remote other than origin, and never \
open pull requests: Taskpod pushes the result and opens the pull request. ${SANDBOX_NOTE:-} For \
browser tests, download the browser of the project's Playwright version first, for example with \
playwright install chromium, without --with-deps: the system libraries are installed."

FACTORY_QUESTIONS_PROMPT="If the request is not scoped well enough to do this step, change \
nothing and end your final message with one line \`TASKPOD_QUESTIONS <JSON array>\`, the JSON on \
that same line. The submitter answers on a web page by picking options, so each array element is \
one decision, as an object: {\"id\": \"short-slug\", \"question\": \"the question\", \"context\": \
\"why it matters (optional)\", \"options\": [{\"label\": \"short answer\", \"detail\": \"what it \
implies (optional)\", \"recommended\": true}]}. Give 2 to 4 options, mark at most one as \
recommended, and keep the options out of the question text. Ask each decision separately. Use an \
empty options list only when the answer has to be free text. The submitter can always write their \
own answer instead of an option."

# factory_load: finds the package and reads its manifest. Fails the run when there is none.
factory_load() {
  local raw
  [[ "$FACTORY_NAME" =~ ^[a-z][a-z0-9-]{0,39}$ ]] || finish error "" "Invalid factory name: '${FACTORY_NAME}'"
  [ ! -d "$FACTORY_ROOT/$FACTORY_NAME" ] || FACTORY_DIR="$FACTORY_ROOT/$FACTORY_NAME"
  if [ -n "${TASKPOD_FACTORY_MANIFEST:-}" ]; then
    raw="$TASKPOD_FACTORY_MANIFEST"
  elif [ -n "$FACTORY_DIR" ] && [ -f "$FACTORY_DIR/factory.json" ]; then
    raw="$(cat "$FACTORY_DIR/factory.json")"
  else
    finish pipeline_not_installed "" "The factory '${FACTORY_NAME}' is not installed: no manifest in \
the Helm values (factories.${FACTORY_NAME}.manifest) and no ${FACTORY_ROOT}/${FACTORY_NAME}/factory.json in the runner image"
  fi
  FACTORY_MANIFEST="$(jq -c 'if type == "object" then . else error("not an object") end' <<<"$raw" 2>/dev/null)" \
    || finish error "" "The manifest of the factory '${FACTORY_NAME}' is not a JSON object"
  local problem
  problem="$(jq -r '
    if (.git // "working-tree") | IN("working-tree", "local-origin") | not then "git must be working-tree or local-origin"
    elif (.requires // []) | (type != "array" or any(.[]; type != "string")) then "requires must be a list of paths"
    elif (.steps // []) | type != "array" then "steps must be a list"
    elif any((.steps // [])[]; (.id // "") | test("^[a-z][a-z0-9_-]{0,39}$") | not) then "every step needs an id (lowercase letters, digits, - and _)"
    elif any((.steps // [])[]; (.prompt // "") | type != "string" or . == "") then "every step needs a prompt"
    elif ((.steps // []) | map(.id) | length) != ((.steps // []) | map(.id) | unique | length) then "step ids must be unique"
    elif (.steps // []) == [] and (.script // "") == "" then "a factory needs steps or a script"
    else empty end' <<<"$FACTORY_MANIFEST")"
  [ -z "$problem" ] || finish error "" "The manifest of the factory '${FACTORY_NAME}' is invalid: ${problem}"
  FACTORY_GIT_MODE="$(jq -r '.git // "working-tree"' <<<"$FACTORY_MANIFEST")"
}

# factory_clone: clones the repository for the factory's git mode and starts the work there. Sets
# BASE_SHA (and FACTORY_ORIGIN in local-origin mode). Continues TASKPOD_CONTINUE_BRANCH when set.
factory_clone() {
  step clone "Clone ${TASKPOD_REPO} (${START_BRANCH})"
  log "cloning ${TASKPOD_REPO} (${START_BRANCH}) for the factory ${FACTORY_NAME} (${FACTORY_GIT_MODE})"
  if [ "$FACTORY_GIT_MODE" = "local-origin" ]; then
    FACTORY_ORIGIN="$WORKDIR/origin.git"
    if ! retry clone_into "$FACTORY_ORIGIN" --bare --single-branch --branch "$START_BRANCH" "$REMOTE_URL"; then
      finish clone_failed "" "git clone of ${TASKPOD_REPO} branch ${START_BRANCH} failed"
    fi
    if [ "$START_BRANCH" != "$TASKPOD_BASE_BRANCH" ]; then
      git -C "$FACTORY_ORIGIN" update-ref "refs/heads/${TASKPOD_BASE_BRANCH}" "refs/heads/${START_BRANCH}"
      git -C "$FACTORY_ORIGIN" symbolic-ref HEAD "refs/heads/${TASKPOD_BASE_BRANCH}"
    fi
    git clone --quiet --branch "$TASKPOD_BASE_BRANCH" "file://$FACTORY_ORIGIN" "$REPO_DIR" 2>&1 \
      || finish clone_failed "" "local clone failed"
    # save_partial (entrypoint.sh) keeps what reached the local origin too.
    # shellcheck disable=SC2034
    LOCAL_ORIGIN="$FACTORY_ORIGIN"
  else
    if ! retry clone_into "$REPO_DIR" --branch "$START_BRANCH" "$REMOTE_URL"; then
      finish clone_failed "" "git clone of ${TASKPOD_REPO} branch ${START_BRANCH} failed"
    fi
  fi
  cd "$REPO_DIR" || finish clone_failed "" "clone directory missing"
  [ "$FACTORY_GIT_MODE" = "local-origin" ] || git checkout --quiet -B "$TASKPOD_WORK_BRANCH"
  BASE_SHA="$(git rev-parse HEAD)"
}

# factory_check_requires: fails with pipeline_not_installed when a file the manifest requires is
# missing from the repository (the factory was not set up in it). Taskpod never sets one up.
factory_check_requires() {
  local path missing=""
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    [ -e "$path" ] || missing+="${missing:+, }${path}"
  done < <(jq -r '(.requires // [])[]' <<<"$FACTORY_MANIFEST")
  [ -z "$missing" ] || finish pipeline_not_installed "" \
    "${TASKPOD_REPO}@${START_BRANCH} is not set up for the factory ${FACTORY_NAME}: missing ${missing}"
}

# factory_fail <result> <summary>: ends the run; keeps the work as partial work once a step that
# may change files has started (SAVE_ENABLED).
factory_fail() {
  [ -z "$SAVE_ENABLED" ] || fail_with_partial "$1" "$2"
  finish "$1" "" "$2"
}

# factory_marker <name>: the value of the last `<name> <value>` line of the step's final message.
factory_marker() {
  printf '%s\n' "$SUMMARY" | grep -E "^\`?$1( |\$)" | tail -n 1 \
    | sed -e 's/^`//' -e 's/`[[:space:]]*$//' -e "s/^$1 \{0,1\}//" || true
}

# factory_run_step <step id>: runs one step of the manifest as a Claude Code session. Ends the run
# when the step fails, asks questions, or does not report a required output. Records the step's
# output (TASKPOD_OUTPUT) for the prompts of later steps, as {output:<id>}.
factory_run_step() {
  local id="$1" spec title prompt model turns system marker questions output_desc value
  local -a flags=()
  spec="$(jq -c --arg id "$id" '(.steps // [])[] | select(.id == $id)' <<<"$FACTORY_MANIFEST")"
  [ -n "$spec" ] || finish error "" "The factory ${FACTORY_NAME} has no step '${id}'"
  title="$(jq -r '.title // .id' <<<"$spec")"
  model="$(jq -r '.model // empty' <<<"$spec")"
  turns="$(jq -r '.maxTurns // empty | tostring' <<<"$spec")"
  output_desc="$(jq -r '.output // empty' <<<"$spec")"
  # Placeholders, replaced in one pass (so a task text with braces stays as it is): {task} the task
  # text with the submitter's answers, {repo}, {base_branch}, {output:<id>} an earlier step's output.
  prompt="$(jq -rn --arg tpl "$(jq -r '.prompt' <<<"$spec")" --rawfile task "$PROMPT_FILE" \
    --arg repo "$TASKPOD_REPO" --arg base "$TASKPOD_BASE_BRANCH" --argjson out "$FACTORY_OUTPUTS" '
    {task: ($task | rtrimstr("\n")), repo: $repo, base_branch: $base} as $v
    | $tpl | gsub("\\{(?<k>task|repo|base_branch|output:[a-z0-9_-]+)\\}";
        if .k | startswith("output:") then $out[.k[7:]] // "{\(.k)}" else $v[.k] end)')"

  system="$FACTORY_PROMPT"
  [ -z "$SETUP_NOTE" ] || system="${system} ${SETUP_NOTE}"
  if [ "$FACTORY_GIT_MODE" = "local-origin" ]; then
    system="${system} Push finished work to origin ${TASKPOD_BASE_BRANCH}: that is a local copy, and what reaches it becomes the pull request."
  else
    system="${system} Leave the finished work in this clone, committed or not, on the branch it is on: it becomes the pull request."
  fi
  [ "$(jq -r '.questions // false' <<<"$spec")" != "true" ] || system="${system} ${FACTORY_QUESTIONS_PROMPT}"
  [ -z "$output_desc" ] || system="${system} End your final message with one line \`TASKPOD_OUTPUT <value>\`, the value on that same line, where the value is: ${output_desc}"
  local extra
  extra="$(jq -r '.appendSystemPrompt // empty' <<<"$spec")"
  [ -z "$extra" ] || system="${system} ${extra}"

  [ -z "$model" ] || flags+=(--model "$model")
  flags+=(--disallowedTools "$(jq -r '["AskUserQuestion"] + (.disallowedTools // []) | unique | join(",")' <<<"$spec")")
  flags+=(--append-system-prompt "$system")
  # A step may opt out of saving partial work (e.g. planning that changes no files).
  [ "$(jq -r '.savePartial == false' <<<"$spec")" = "true" ] || SAVE_ENABLED=1

  step "$id" "${title}${model:+ (${model})}"
  log "running the step ${id} of ${FACTORY_NAME}${model:+ (model ${model})}"
  MAX_TURNS="${turns:-$MAX_TURNS}" run_claude "$WORKDIR/step-${id}.jsonl" "$prompt" "${flags[@]}"
  classify "$WORKDIR/step-${id}.jsonl"
  [ "$CODE" = "ok" ] || factory_fail "$CODE" "$SUMMARY"

  marker="$(factory_marker TASKPOD_QUESTIONS)"
  if [ -n "$marker" ]; then
    # Question objects or plain strings; the orchestrator normalizes both.
    questions="$(printf '%s' "$marker" | jq -c 'if type == "array" and length > 0
      then map(if type == "object" or type == "string" then . else tostring end) else error end' 2>/dev/null || true)"
    [ -n "$questions" ] || finish error "" "The step ${id} asked questions in an unreadable format"
    # Read by the orchestrator from the pod log: questions can exceed the termination message's limit.
    echo "TASKPOD_QUESTIONS $questions"
    factory_fail needs_input ""
  fi
  if [ -n "$output_desc" ]; then
    value="$(factory_marker TASKPOD_OUTPUT)"
    [ -n "$value" ] || factory_fail error "The step ${id} did not report its output (TASKPOD_OUTPUT). ${SUMMARY}"
    FACTORY_OUTPUTS="$(jq -c --arg k "$id" --arg v "$value" '. + {($k): $v}' <<<"$FACTORY_OUTPUTS")"
    log "output of ${id}: ${value}"
  fi
  FACTORY_SESSIONS=$((FACTORY_SESSIONS + 1))
  FACTORY_SUMMARIES+="**${title}**"$'\n'"${SUMMARY}"$'\n\n'
}

# factory_run_steps: every step of the manifest, in order.
factory_run_steps() {
  local id
  while IFS= read -r id; do
    factory_run_step "$id"
  done < <(jq -r '(.steps // [])[].id' <<<"$FACTORY_MANIFEST")
}

# factory_publish: pushes the result as the work branch and finishes the run (ok or no_changes).
factory_publish() {
  local head
  [ "$FACTORY_SESSIONS" -le 1 ] || SUMMARY="${FACTORY_SUMMARIES%$'\n\n'}"
  cd "$REPO_DIR" || finish error "" "clone directory missing"
  if [ "$FACTORY_GIT_MODE" = "local-origin" ]; then
    head="$(git -C "$FACTORY_ORIGIN" rev-parse "refs/heads/${TASKPOD_BASE_BRANCH}")"
    if [ "$head" = "$BASE_SHA" ]; then
      [ -z "$SAVE_ENABLED" ] || ! holds_unpushed_work \
        || fail_with_partial stopped "The factory ended without pushing its work to origin ${TASKPOD_BASE_BRANCH}. ${SUMMARY}"
      finish no_changes "" "$SUMMARY"
    fi
    git -C "$FACTORY_ORIGIN" merge-base --is-ancestor "$BASE_SHA" "$head" \
      || factory_fail error "the base branch was rewritten during the run"
  else
    step push "Commit and push ${TASKPOD_WORK_BRANCH}"
    clear_stale_index_lock
    stage_all || fail_with_partial error "Some of the files could not be added to Git (see the log)"
    if ! git diff --cached --quiet; then
      git -c core.hooksPath=/dev/null commit --quiet --no-verify -m "$TASKPOD_TITLE" -m "Task: $TASKPOD_TASK_ID"
    fi
    head="$(git rev-parse HEAD)"
    [ "$head" != "$BASE_SHA" ] || finish no_changes "" "$SUMMARY"
    git merge-base --is-ancestor "$BASE_SHA" "$head" \
      || factory_fail error "the factory rewrote the history it started from"
  fi
  local gitdir="$REPO_DIR"
  if [ "$FACTORY_GIT_MODE" = "local-origin" ]; then
    gitdir="$FACTORY_ORIGIN"
    step push "Push ${TASKPOD_WORK_BRANCH}"
  fi
  log "pushing ${TASKPOD_WORK_BRANCH} (${head})"
  publish_work "$gitdir" "$head"  # finishes with push_failed when GitHub refuses the push
  head="$PUSHED"
  SAVE_ENABLED=""
  write_result ok "$head" "$SUMMARY"  # the code is safe: a SIGTERM or a kill from here on changes nothing
  # shellcheck disable=SC2034  # read by on_term in entrypoint.sh
  RESULT_FINAL=ok
  # A script may publish more after the code is safe (wavework pushes its beads here).
  if declare -F factory_after_push > /dev/null; then
    factory_after_push "$head" || log "warning: factory_after_push failed"
  fi
  finish ok "$head" "$SUMMARY"
}

# The default run, for factories without a script, and for scripts that only add hooks.
factory_default_run() {
  factory_clone
  factory_check_requires
  run_setup
  if declare -F factory_before_steps > /dev/null; then
    factory_before_steps || finish error "" "The factory ${FACTORY_NAME} failed to prepare the run"
  fi
  factory_run_steps
  factory_publish
}

run_factory_pipeline() {
  local script
  factory_load
  script="$(jq -r '.script // empty' <<<"$FACTORY_MANIFEST")"
  if [ -n "$script" ]; then
    [ -n "$FACTORY_DIR" ] && [[ "$script" != /* && "$script" != *..* ]] && [ -f "$FACTORY_DIR/$script" ] \
      || finish pipeline_not_installed "" "The factory ${FACTORY_NAME} names the script '${script}', which is not in ${FACTORY_ROOT}/${FACTORY_NAME}"
    # shellcheck source=/dev/null
    . "$FACTORY_DIR/$script"
  fi
  if declare -F run_factory > /dev/null; then
    run_factory
    finish error "" "The factory ${FACTORY_NAME}'s run_factory returned without a result"
  fi
  factory_default_run
}
