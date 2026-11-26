# shellcheck shell=bash
# `wavework` pipeline (BUILD_SPEC 10.5), sourced by entrypoint.sh.
#
# wavework's skills have `baseBranch` written into them at `wavework init` and push the
# finished epic to `origin/<baseBranch>`. So `origin` here is a local bare copy of the
# repository: wavework pushes there as it would on a developer's machine, and only this
# script pushes the result to GitHub, as the Taskpod work branch. wavework has no code
# remote on GitHub and cannot reach the real base branch (DECISIONS.md, M1b).
#
# Beads live in beads' own Dolt database, synced through `sync.remote` in
# .beads/config.yaml (refs/dolt/data on GitHub), not through origin. They are bootstrapped
# at the start and pushed only after a successful run.

UNATTENDED_PROMPT="This is an unattended run: no human can answer and AskUserQuestion is not \
available. Wherever a skill says to ask the user, take its default option (for watching CI: \
Skip). Wherever it says to stop and report, stop and report. Background commands are not \
available: never end your turn to wait for something, run it in the foreground. \
${SANDBOX_NOTE:-} For browser tests, download the browser of the project's Playwright version first, for example with playwright install chromium, without --with-deps: the system \
libraries are installed."

# bd_quiet <bd args...>: runs bd, keeps the last lines of its output (it prints progress bars).
bd_quiet() {
  local out status
  out="$(bd "$@" 2>&1)"
  status=$?
  printf '%s\n' "$out" | tr '\r' '\n' | grep -v -E $'^\e|chunks' | tail -n 2
  return "$status"
}

# wave_beads <epic>: prints the epic and its children (title, status, blocking dependencies) as
# TASKPOD_WAVEWORK lines for the task page's wave view (BUILD_SPEC 10.6). Best effort: never fails.
wave_beads() {
  local epic="$1" title
  title="$(bd show "$epic" --json 2>/dev/null | jq -r 'if type == "array" then .[0] else . end | .title // empty' 2>/dev/null || true)"
  jq -cn --arg id "$epic" --arg t "$title" '{k: "epic", id: $id, title: $t[:160]}' | sed 's/^/TASKPOD_WAVEWORK /' || true
  { bd list --parent "$epic" --all --brief --limit 0 --json 2>/dev/null || true; } \
    | jq -c 'if type == "array" then .[] else empty end
             | {k: "bead", id, title: ((.title // "") | .[:160]), status,
                deps: [.dependencies[]? | select(.type == "blocks") | .depends_on_id]}' 2>/dev/null \
    | sed 's/^/TASKPOD_WAVEWORK /' || true
}

run_wavework() {
  local origin="$WORKDIR/origin.git" base_sha new_sha epic marker questions models

  # 1. Bare copy of the base branch as origin, and the working clone from it. When the attempt
  #    continues earlier work (START_BRANCH, entrypoint.sh), the local origin's base branch is that
  #    branch: wavework then builds and pushes on top of it.
  step clone "Clone ${TASKPOD_REPO} (${START_BRANCH})"
  log "cloning ${TASKPOD_REPO} (${START_BRANCH}) for wavework"
  if ! retry clone_into "$origin" --bare --single-branch --branch "$START_BRANCH" "$REMOTE_URL"; then
    finish clone_failed "" "git clone of ${TASKPOD_REPO} branch ${START_BRANCH} failed"
  fi
  if [ "$START_BRANCH" != "$TASKPOD_BASE_BRANCH" ]; then
    git -C "$origin" update-ref "refs/heads/${TASKPOD_BASE_BRANCH}" "refs/heads/${START_BRANCH}"
    git -C "$origin" symbolic-ref HEAD "refs/heads/${TASKPOD_BASE_BRANCH}"
  fi
  git clone --quiet --branch "$TASKPOD_BASE_BRANCH" "file://$origin" "$REPO_DIR" 2>&1 \
    || finish clone_failed "" "local clone failed"
  cd "$REPO_DIR" || finish clone_failed "" "clone directory missing"
  base_sha="$(git rev-parse HEAD)"
  # Both read by save_partial in entrypoint.sh, which sources this file.
  # shellcheck disable=SC2034
  BASE_SHA="$base_sha"
  # shellcheck disable=SC2034
  WAVEWORK_ORIGIN="$origin"  # save_partial also keeps waves already pushed there

  # 2. Preconditions, before any model call. Taskpod never runs `wavework init`.
  if [ ! -f .claude/wavework.json ] || [ ! -f .beads/config.yaml ]; then
    finish pipeline_not_installed "" \
      "${TASKPOD_REPO}@${TASKPOD_BASE_BRANCH} has no .claude/wavework.json or no beads setup (.beads/config.yaml)"
  fi
  local configured_base
  configured_base="$(jq -r '.baseBranch // empty' .claude/wavework.json)"
  if [ "$configured_base" != "$TASKPOD_BASE_BRANCH" ]; then
    finish error "" "wavework's baseBranch is '${configured_base}', but the task's base branch is '${TASKPOD_BASE_BRANCH}'"
  fi
  models="$(jq -r '[.models.planning // "opus", .models.orchestration // "opus"] | join(" ")' .claude/wavework.json)"
  local plan_model="${models% *}" orch_model="${models#* }"

  step beads "Bootstrap beads"
  git config beads.role maintainer
  log "bootstrapping beads"
  if ! retry bd_quiet bootstrap --non-interactive; then
    finish error "" "bd bootstrap failed"
  fi

  # 3. text-to-task: epic and children, or questions.
  local t2t_prompt
  t2t_prompt="/text-to-task $(cat "$PROMPT_FILE")

This is an unattended run: no human can answer questions and AskUserQuestion is not available.
If the request is scoped well enough, create the beads, then end your final message with a line
\`TASKPOD_EPIC <epic-id>\`. If it is not, create nothing and end your final message with one line
\`TASKPOD_QUESTIONS <JSON array>\`, the JSON on that same line. The submitter answers on a web
page by picking options, so each array element is one decision, as an object:
{\"id\": \"short-slug\", \"question\": \"the question\", \"context\": \"why it matters (optional)\",
\"options\": [{\"label\": \"short answer\", \"detail\": \"what it implies (optional)\", \"recommended\": true}]}
Give 2 to 4 options, mark at most one as recommended, and keep the options out of the question
text. Ask each decision separately instead of combining several in one question. Use an empty
options list only when the answer has to be free text. The submitter can always write their own
answer instead of an option."

  step plan "Plan with text-to-task (${plan_model})"
  log "running text-to-task (model ${plan_model})"
  run_claude "$WORKDIR/text-to-task.jsonl" "$t2t_prompt" \
    --model "$plan_model" --disallowedTools AskUserQuestion --append-system-prompt "$UNATTENDED_PROMPT"
  classify "$WORKDIR/text-to-task.jsonl"
  [ "$CODE" = "ok" ] || finish "$CODE" "" "$SUMMARY"

  marker="$(printf '%s\n' "$SUMMARY" | grep -E '^`?TASKPOD_(EPIC|QUESTIONS) ' | tail -n 1 | sed -e 's/^`//' -e 's/`[[:space:]]*$//' || true)"
  case "$marker" in
    "TASKPOD_QUESTIONS "*)
      # Question objects (BUILD_SPEC 10.5) or plain strings; the orchestrator normalizes both.
      questions="$(printf '%s' "${marker#TASKPOD_QUESTIONS }" | jq -c 'if type == "array" and length > 0
        then map(if type == "object" or type == "string" then . else tostring end) else error end' 2>/dev/null || true)"
      [ -n "$questions" ] || finish error "" "text-to-task asked questions in an unreadable format"
      # The orchestrator reads this line from the pod log; the termination message carries
      # only the result code, because questions can exceed its 4096-byte limit.
      echo "TASKPOD_QUESTIONS $questions"
      finish needs_input "" ""
      ;;
    "TASKPOD_EPIC "*)
      epic="${marker#TASKPOD_EPIC }"
      epic="${epic%%[[:space:]]*}"
      ;;
    *) finish error "" "text-to-task ended without an epic or questions. ${SUMMARY}" ;;
  esac
  if ! [[ "$epic" =~ ^[A-Za-z0-9._-]+$ ]] || ! bd show "$epic" >/dev/null 2>&1; then
    finish error "" "text-to-task reported an epic that does not exist: ${epic}"
  fi
  log "epic ${epic}"

  # 4. next-task: implement the epic and push it to the local origin.
  step implement "Implement ${epic} with next-task (${orch_model})"
  log "running next-task ${epic} (model ${orch_model})"
  SAVE_ENABLED=1
  wave_beads "$epic"
  export TASKPOD_WAVE_EPIC="$epic"  # condense.jq then adds the wave progress lines (waves.jq)
  run_claude "$WORKDIR/next-task.jsonl" "/next-task ${epic}" \
    --model "$orch_model" --disallowedTools AskUserQuestion --append-system-prompt "$UNATTENDED_PROMPT"
  unset TASKPOD_WAVE_EPIC
  wave_beads "$epic"
  classify "$WORKDIR/next-task.jsonl"
  # A failure keeps the waves already pushed to the local origin and the working tree (BUILD_SPEC 10.3).
  [ "$CODE" = "ok" ] || fail_with_partial "$CODE" "$SUMMARY"

  # 5. What reached the local origin? Only commits on top of the base count.
  new_sha="$(git -C "$origin" rev-parse "refs/heads/${TASKPOD_BASE_BRANCH}")"
  if [ "$new_sha" = "$base_sha" ]; then
    if [ "$(bd show "$epic" --json 2>/dev/null | jq -r 'if type == "array" then .[0] else . end | .status' 2>/dev/null)" = "closed" ]; then
      finish no_changes "" "$SUMMARY"
    else
      fail_with_partial error "next-task stopped before pushing. ${SUMMARY}"
    fi
  fi
  # shellcheck disable=SC2034  # read by save_partial in entrypoint.sh
  SAVE_ENABLED=""
  if ! git -C "$origin" merge-base --is-ancestor "$base_sha" "$new_sha"; then
    finish error "" "the base branch was rewritten during the run"
  fi

  # 6. Push the result to GitHub as the work branch, then publish the beads.
  step push "Push ${TASKPOD_WORK_BRANCH}"
  log "pushing ${TASKPOD_WORK_BRANCH} (${new_sha})"
  if ! retry git -C "$origin" push --quiet "$REMOTE_URL" "${new_sha}:refs/heads/${TASKPOD_WORK_BRANCH}" 2>&1; then
    finish push_failed "$new_sha" "git push of ${TASKPOD_WORK_BRANCH} failed"
  fi
  log "pushing beads"
  if ! retry bd_quiet dolt push; then
    log "warning: bd dolt push failed; the code is pushed, the beads are not"
  fi

  finish ok "$new_sha" "$SUMMARY"
}
