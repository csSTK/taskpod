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
Skip). Wherever it says to stop and report, stop and report, and end your final message with one \
line 'TASKPOD_NEEDS <kind>: <text>': the text says in one or two plain sentences what the submitter \
has to decide or do next, and the kind is decision (a choice only they can make), environment \
(something this sandbox cannot run) or fix (a problem that is still open). Background commands are not \
available: never end your turn to wait for something, run it in the foreground. \
${SANDBOX_NOTE:-} For browser tests, download the browser of the project's Playwright version first, for example with playwright install chromium, without --with-deps: the system \
libraries are installed."

# bd_quiet <bd args...>: runs bd, keeps the last lines of its output (it prints progress bars). Some
# calls talk to GitHub, so it is limited to BD_TIMEOUT seconds and a SIGTERM is handled meanwhile.
bd_quiet() {
  local out="$WORKDIR/bd.out" status=0
  net "${BD_TIMEOUT:-$GIT_TIMEOUT}" bd "$@" > "$out" 2>&1 || status=$?
  tr '\r' '\n' < "$out" | grep -v -E $'^\e|chunks' | tail -n 2
  return "$status"
}

# push_beads: publishes the beads. Another task or a person may have pushed theirs since this run
# fetched them; the push is refused until those are merged in. beads-sync.mjs (kept in step with
# wavework's templates/scripts/beads-sync.mjs) does that without losing a bead: when both sides gave
# one ID to different beads, this run's bead gets a new ID; when both changed the same bead, the
# published version wins and this run's close and notes are applied on top.
push_beads_once() {
  local out="$WORKDIR/bd.out" status=0 line
  net "$BD_TIMEOUT" node "$LIB_DIR/beads-sync.mjs" push --published-wins \
    --since "$BEADS_SINCE" > "$out" 2>&1 || status=$?
  while IFS= read -r line; do log "$line"; done < <(grep '^beads-sync: ' "$out")
  return "$status"
}
push_beads() { BD_TIMEOUT=600 RETRY_ATTEMPTS=6 retry push_beads_once; }  # 6 tries, 75 s of pauses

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

# Blocking dependencies of a bead, from `bd list` (depends_on_id, type) or `bd show` (id, dependency_type).
JQ_BLOCKERS='[.dependencies[]? | select((.type // .dependency_type) == "blocks") | (.depends_on_id // .id)]'

bead_json() {  # bead_json <id>: the bead as one object, or nothing
  bd show "$1" --json 2>/dev/null | jq -c 'if type == "array" then .[0] else . end // empty' 2>/dev/null || true
}
bead_status() { bead_json "$1" | jq -r '.status // empty' 2>/dev/null || true; }
child_list() {  # child_list <epic>: its children as a JSON array; fails when beads cannot list them
  local out try
  for try in 1 2 3; do
    [ "$try" = 1 ] || sleep 2
    if out="$(bd list --parent "$1" --all --brief --limit 0 --json 2>"$WORKDIR/bd-list.err" \
        | jq -c 'if type == "array" then . else [] end' 2>/dev/null)"; then
      printf '%s' "${out:-[]}"
      return 0
    fi
  done
  log "warning: bd list --parent $1 failed: $(tail -n 1 "$WORKDIR/bd-list.err" 2>/dev/null)" >&2
  return 1
}
has_open_tasks() {  # has_open_tasks <children>: whether a direct child that isn't an epic is still open
  [ "$(jq '[.[] | select(.issue_type != "epic" and .status != "closed")] | length' <<<"$1")" != 0 ]
}

# epic_implemented <epic>: whether every task under the epic, at any depth, is closed. The epics
# themselves may be open: next-task closes an epic only once its final checks passed.
epic_implemented() {
  local kids sub
  kids="$(child_list "$1")" || return 1
  jq -e 'length > 0 and all(.[]; .issue_type == "epic" or .status == "closed")' <<<"$kids" > /dev/null 2>&1 || return 1
  for sub in $(jq -r '.[] | select(.issue_type == "epic" and .status != "closed") | .id' <<<"$kids"); do
    epic_implemented "$sub" || return 1
  done
}

# plan_run <epic>: works out the units of the run without changing any bead. Sets
#   PREP_BEADS  open beads outside the epic that its beads depend on (directly or through each
#               other), for one next-task-beads session before anything else
#   EPIC_ORDER  the open sub-epics at any depth, each after the sub-epics it depends on and before
#               its parent, then the epic itself
#   PLAN_ERROR  set instead when no order works: a dependency loop, or an open epic outside
plan_run() {
  local top="$1" tree='[]' queue=("$1") visited=" " seen=" " id kids b ids n=0
  local -a more ext
  PLAN_ERROR="" PREP_BEADS="" EPIC_ORDER=""
  # Every bead under the epic, each with the epic it belongs to.
  while [ "${#queue[@]}" -gt 0 ] && [ "$n" -lt 200 ]; do
    id="${queue[0]}"; queue=("${queue[@]:1}")
    case "$visited" in *" $id "*) continue ;; esac
    visited+="$id "; n=$((n + 1))
    kids="$(child_list "$id")" || { PLAN_ERROR="beads could not list the tasks of ${id} (bd list failed)"; return; }
    tree="$(jq -c --arg p "$id" --argjson k "$kids" '. + ($k | map(. + {parent: $p}))' <<<"$tree")"
    mapfile -t more < <(jq -r '.[] | select(.issue_type == "epic" and .status != "closed") | .id' <<<"$kids")
    queue+=("${more[@]}")
  done
  ids="$(jq -c --arg t "$top" '[$t] + [.[].id]' <<<"$tree")"

  # Open blockers outside the epic, and theirs in turn.
  mapfile -t ext < <(jq -r --argjson ids "$ids" ".[] | select(.issue_type != \"epic\" and .status != \"closed\")
    | ${JQ_BLOCKERS}[] | select(. as \$d | \$ids | index(\$d) | not)" <<<"$tree" | sort -u)
  while [ "${#ext[@]}" -gt 0 ]; do
    id="${ext[0]}"; ext=("${ext[@]:1}")
    case "$seen" in *" $id "*) continue ;; esac
    seen+="$id "
    b="$(bead_json "$id")"
    if [ -z "$b" ]; then
      PLAN_ERROR="${top} depends on ${id}, which beads does not know"; return
    fi
    [ "$(jq -r '.status' <<<"$b")" = "closed" ] && continue
    if [ "$(jq -r '.issue_type' <<<"$b")" = "epic" ]; then
      PLAN_ERROR="${top} depends on the open epic ${id} outside it. Implement ${id} first, then run this task again."; return
    fi
    PREP_BEADS+="${PREP_BEADS:+ }${id}"
    mapfile -t more < <(jq -r '[.dependencies[]? | select((.type // .dependency_type) == "blocks" and .status != "closed")
      | (.depends_on_id // .id)][]' <<<"$b")
    for b in "${more[@]}"; do
      if jq -e --arg d "$b" 'index($d)' <<<"$ids" >/dev/null; then
        PLAN_ERROR="dependency loop: ${top} depends on ${id} outside it, which depends on ${b} inside it"; return
      fi
      ext+=("$b")
    done
  done

  # Epics in dependency order: a sub-epic before its parent, and before every epic whose beads depend
  # on its beads. Siblings without an order between them go by id.
  EPIC_ORDER="$(jq -r --arg t "$top" "
    (map({key: .id, value: .}) | from_entries) as \$by
    | ([\$t] + [.[] | select(.issue_type == \"epic\" and .status != \"closed\") | .id]) as \$nodes
    | [ (.[] | select(.issue_type == \"epic\" and .status != \"closed\") | [.parent, .id]),
        (.[] | select(.issue_type != \"epic\" and .status != \"closed\") | . as \$b | ${JQ_BLOCKERS}[]
          | \$by[.] | select(. != null and .status != \"closed\")
          | (if .issue_type == \"epic\" then .id else .parent end) | select(. != \$b.parent)
          | [\$b.parent, .]) ]
    | map(select((.[0] as \$a | \$nodes | index(\$a)) and (.[1] as \$c | \$nodes | index(\$c)))) as \$edges
    | {done: [], left: \$nodes, stuck: false}
    | until(.left == [] or .stuck;
        .done as \$d
        | [.left[] | . as \$x | select(([\$edges[] | select(.[0] == \$x) | .[1]] - \$d) == [])] as \$ready
        | if \$ready == [] then .stuck = true
          else .done += (\$ready | sort_by(split(\".\") | map(tonumber? // .))) | .left -= \$ready end)
    | if .stuck then \"LOOP \" + (.left | join(\" \")) else .done | join(\" \") end" <<<"$tree")"
  case "$EPIC_ORDER" in
    "LOOP "*) PLAN_ERROR="dependency loop between the epics ${EPIC_ORDER#LOOP }: no order lets next-task run them"; return ;;
    "") PLAN_ERROR="could not work out the order of the epics under ${top}"; return ;;
  esac
  [ -z "$PREP_BEADS" ] || log "open blockers outside ${top}: ${PREP_BEADS}"
  [ "$EPIC_ORDER" = "$top" ] || log "epics in order: ${EPIC_ORDER}"
}

# close_beads_in <repository> <range> <reason>: closes the open beads named in the range's commits.
# wavework names each child's commit "<title> (<bead-id>)"; the WIP commits of save_partial name
# none, so a half-done bead stays open. Oldest first: bd refuses to close a bead while one it
# depends on is open. Sets CLOSED_BEADS. Best effort: never fails the run.
close_beads_in() {
  local dir="$1" range="$2" reason="$3" sha subject id ids
  CLOSED_BEADS=""
  while read -r sha subject; do
    [[ "$subject" == "WIP (taskpod)"* ]] && continue
    [[ "$subject" =~ \(([A-Za-z0-9._-]+(,[[:space:]]*[A-Za-z0-9._-]+)*)\)[[:space:]]*$ ]] || continue
    IFS=', ' read -ra ids <<<"${BASH_REMATCH[1]}"
    for id in "${ids[@]}"; do
      [ -n "$id" ] || continue
      # Only open beads that aren't epics: an epic is done only once all its children are.
      bead_json "$id" | jq -e '.status != "closed" and .issue_type != "epic"' > /dev/null 2>&1 || continue
      if bd_quiet close "$id" --reason "Committed in ${sha} ${reason}" > /dev/null; then
        CLOSED_BEADS+=" ${id}"
      else
        log "warning: bd close ${id} failed"
      fi
    done
  done < <(git -C "$dir" log --reverse --format='%h %s' "$range" 2>/dev/null)
}

# close_committed_beads <origin>: on a continued run, closes the beads an earlier attempt of this
# task committed but never closed. wavework closes beads only once a whole epic is pushed, and a
# stopped run pushes no beads, so they arrive open again and next-task would implement them a
# second time. Only commits on top of the real base branch count.
close_committed_beads() {
  local origin="$1"
  [ "$START_BRANCH" != "$TASKPOD_BASE_BRANCH" ] || return 0
  if ! retry git_net -C "$origin" fetch --quiet "$REMOTE_URL" \
       "+refs/heads/${TASKPOD_BASE_BRANCH}:refs/taskpod/base" > /dev/null 2>&1; then
    log "warning: could not fetch ${TASKPOD_BASE_BRANCH}; not checking which beads are already committed"
    return 0
  fi
  close_beads_in "$origin" "refs/taskpod/base..refs/heads/${TASKPOD_BASE_BRANCH}" \
    "by an earlier attempt of this task (${START_BRANCH})"
  [ -z "$CLOSED_BEADS" ] || log "closed beads already committed on ${START_BRANCH}:${CLOSED_BEADS}"
}

# stop_run <epic> <summary>: next-task ended its session on purpose before it finished the epic.
# Saves the work and ends with `stopped`. When every task of the epic is committed, only the final
# checks are open (tests that fail or cannot run in the sandbox, a review finding): `implemented`
# in the result then makes the orchestrator open a draft pull request instead of failing the task.
stop_run() {
  local epic="$1" summary="$2" commit
  trap - ERR
  write_result stopped "" "$summary"  # first, so it survives a kill during the push
  trap '' TERM
  save_partial stopped
  commit="$PARTIAL_COMMIT"
  # A continued run that added nothing: the work branch already holds the earlier attempts' work.
  [ -n "$commit" ] || [ "$START_BRANCH" != "$TASKPOD_WORK_BRANCH" ] || commit="$BASE_SHA"
  # A revision (TASKPOD_SAVE_PARTIAL=0) has its pull request already.
  if [ -n "$commit" ] && [ "${TASKPOD_SAVE_PARTIAL:-1}" != 0 ]; then
    write_result stopped "$PARTIAL_COMMIT" "$summary"
    close_beads_in "$REPO_DIR" "${BASE_SHA}..${commit}" "by a Taskpod run that stopped at its final checks (${TASKPOD_WORK_BRANCH})"
    if epic_implemented "$epic"; then
      # shellcheck disable=SC2034  # read by write_result in entrypoint.sh
      IMPLEMENTED=1
      log "every task of ${epic} is committed on ${TASKPOD_WORK_BRANCH}; only the final checks are open"
      write_result stopped "$commit" "$summary"
      push_beads || log "warning: bd dolt push failed"
      finish stopped "$commit" "$summary"
    fi
  fi
  finish stopped "$PARTIAL_COMMIT" "$summary"
}

run_wavework() {
  local origin="$WORKDIR/origin.git" base_sha new_sha epic marker questions models bd_error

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
  # Without this the agent takes its own unmerged commits for work that is already merged.
  if [ "$START_BRANCH" != "$TASKPOD_BASE_BRANCH" ]; then
    UNATTENDED_PROMPT="${UNATTENDED_PROMPT} This run continues earlier work of the same task. \
origin is a local copy whose ${TASKPOD_BASE_BRANCH} starts from the task's branch ${START_BRANCH}, so \
commits you find on origin/${TASKPOD_BASE_BRANCH} may exist only on that branch, not on GitHub's \
${TASKPOD_BASE_BRANCH}. Never report them as merged or as being on ${TASKPOD_BASE_BRANCH}: they get a \
pull request after this run."
  fi
  models="$(jq -r '[.models.planning // "opus", .models.orchestration // "opus"] | join(" ")' .claude/wavework.json)"
  local plan_model="${models% *}" orch_model="${models#* }"

  # Per-repository setup, in the main clone (wavework's worktrees share what it installs outside
  # the repository, e.g. in $HOME).
  run_setup
  [ -z "$SETUP_NOTE" ] || UNATTENDED_PROMPT="${UNATTENDED_PROMPT} ${SETUP_NOTE}"

  step beads "Bootstrap beads"
  git config beads.role maintainer
  log "bootstrapping beads"
  BEADS_SINCE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"  # what changed after this is this run's work (push_beads)
  if ! retry bd_quiet bootstrap --non-interactive; then
    finish error "" "bd bootstrap failed"
  fi

  # 3. text-to-task: epic and children, or questions.
  local t2t_prompt
  t2t_prompt="/text-to-task $(cat "$PROMPT_FILE")

This is an unattended run: no human can answer questions and AskUserQuestion is not available.
If the request is scoped well enough, create the beads, then end your final message with a line
\`TASKPOD_EPIC <epic-id>\`. Create exactly one epic, and make every child of it an implementable
task with a model label, never another epic: next-task hands each direct child to one implementer,
so it cannot run a sub-epic. However large the request, keep it to that one level, and group the
work with priorities and dependencies instead of sub-epics. Do not ask the submitter how to
structure the epic. If the request is not scoped well enough, create nothing and end your final message with one line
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
  [[ "$epic" =~ ^[A-Za-z0-9._-]+$ ]] || finish error "" "text-to-task reported an epic that does not exist: ${epic}"
  if ! bd show "$epic" > "$WORKDIR/bd-show.out" 2>&1; then
    # Only "not found" means a wrong id. Anything else (an unreadable database) is bd's own error.
    bd_error="$(grep -v -E '^(Warning|Hint):|^[[:space:]]*$' "$WORKDIR/bd-show.out" | tail -n 1 | cut -c1-300 || true)"
    case "$bd_error" in
      ""|*"not found"*) finish error "" "text-to-task reported an epic that does not exist: ${epic}" ;;
      *) finish error "" "bd could not read the epic ${epic}: ${bd_error}" ;;
    esac
  fi
  log "epic ${epic}"
  close_committed_beads "$origin"

  # 4. Implement and push to the local origin. next-task runs only an epic's direct children and
  #    stops on an open blocker outside the epic, so the run goes in units (plan_run): first the
  #    open beads outside the epic that it depends on, with next-task-beads; then every open
  #    sub-epic, dependencies first; then the epic itself. Each unit builds on the ones before it,
  #    since each pushes to the local origin's base branch.
  plan_run "$epic"
  [ -z "$PLAN_ERROR" ] || finish error "" "$PLAN_ERROR"
  SAVE_ENABLED=1
  local unit unit_sha kids summaries="" sessions=0 base_ref="refs/heads/${TASKPOD_BASE_BRANCH}"
  if [ -n "$PREP_BEADS" ]; then
    step implement "Implement ${PREP_BEADS} with next-task-beads (${orch_model})"
    log "running next-task-beads ${PREP_BEADS} (model ${orch_model}): open beads outside ${epic} that it depends on"
    run_claude "$WORKDIR/next-task-beads.jsonl" "/next-task-beads ${PREP_BEADS}" \
      --model "$orch_model" --disallowedTools AskUserQuestion --append-system-prompt "$UNATTENDED_PROMPT"
    classify "$WORKDIR/next-task-beads.jsonl"
    # A failure keeps the waves already pushed to the local origin and the working tree (BUILD_SPEC 10.3).
    [ "$CODE" = "ok" ] || fail_with_partial "$CODE" "$SUMMARY"
    for unit in $PREP_BEADS; do
      [ "$(bead_status "$unit")" = "closed" ] \
        || fail_with_partial stopped "next-task-beads stopped before finishing ${unit}, which ${epic} depends on. ${SUMMARY}"
    done
    summaries="**${PREP_BEADS}** (blockers of ${epic})"$'\n'"${SUMMARY}"$'\n\n'
    sessions=$((sessions + 1))
  fi
  for unit in $EPIC_ORDER; do
    if [ "$unit" = "$epic" ] && [ "$EPIC_ORDER" != "$epic" ]; then
      kids="$(child_list "$epic")" \
        || fail_with_partial error "beads could not list the tasks of ${epic} after its sub-epics were done (bd list failed)"
      if ! has_open_tasks "$kids"; then
        # Only sub-epics, all done now: nothing left for a next-task session.
        log "closing ${epic}: its sub-epics are done"
        bd_quiet close "$epic" --reason "All sub-epics are done" >/dev/null || log "warning: bd close ${epic} failed"
        wave_beads "$epic"
        continue
      fi
    fi
    step implement "Implement ${unit} with next-task (${orch_model})"
    log "running next-task ${unit} (model ${orch_model})"
    unit_sha="$(git -C "$origin" rev-parse "$base_ref")"
    wave_beads "$unit"
    export TASKPOD_WAVE_EPIC="$unit"  # condense.jq then adds the wave progress lines (waves.jq)
    run_claude "$WORKDIR/next-task-${unit}.jsonl" "/next-task ${unit}" \
      --model "$orch_model" --disallowedTools AskUserQuestion --append-system-prompt "$UNATTENDED_PROMPT"
    unset TASKPOD_WAVE_EPIC
    wave_beads "$unit"
    classify "$WORKDIR/next-task-${unit}.jsonl"
    [ "$CODE" = "ok" ] || fail_with_partial "$CODE" "$SUMMARY"
    if [ "$unit" != "$epic" ] && [ "$(bead_status "$unit")" != "closed" ]; then
      stop_run "$epic" "next-task stopped before finishing ${unit}, a sub-epic of ${epic}. ${SUMMARY}"
    fi
    # The epic's own session ended without a push. The base branch may still have moved: the blockers
    # and the sub-epics push there too, and their work alone must not pass for the whole epic.
    if [ "$unit" = "$epic" ] && [ "$(git -C "$origin" rev-parse "$base_ref")" = "$unit_sha" ] \
       && [ "$(bead_status "$epic")" != "closed" ]; then
      stop_run "$epic" "next-task stopped before pushing ${epic}. ${SUMMARY}"
    fi
    summaries+="**${unit}**"$'\n'"${SUMMARY}"$'\n\n'
    sessions=$((sessions + 1))
  done
  if [ "$sessions" -gt 1 ]; then
    SUMMARY="${summaries%$'\n\n'}"
  fi

  # 5. What reached the local origin? Only commits on top of the base count. A stop without a push
  #    ended the run above, so here the epic needed no change, unless it was closed without its push.
  new_sha="$(git -C "$origin" rev-parse "$base_ref")"
  if [ "$new_sha" = "$base_sha" ]; then
    ! holds_unpushed_work commits \
      || fail_with_partial stopped "The epic was closed, but its commits were not pushed. ${SUMMARY}"
    finish no_changes "" "$SUMMARY"
  fi
  if ! git -C "$origin" merge-base --is-ancestor "$base_sha" "$new_sha"; then
    fail_with_partial error "the base branch was rewritten during the run"
  fi

  # 6. Push the result to GitHub as the work branch, then publish the beads. Until the push is
  #    done, a SIGTERM still saves the work as partial work (SAVE_ENABLED).
  step push "Push ${TASKPOD_WORK_BRANCH}"
  log "pushing ${TASKPOD_WORK_BRANCH} (${new_sha})"
  publish_work "$origin" "$new_sha"  # finishes with push_failed when GitHub refuses the push
  new_sha="$PUSHED"
  # shellcheck disable=SC2034  # read by save_partial in entrypoint.sh
  SAVE_ENABLED=""
  write_result ok "$new_sha" "$SUMMARY"  # the code is safe: a SIGTERM or a kill from here on changes nothing
  # shellcheck disable=SC2034  # read by on_term in entrypoint.sh
  RESULT_FINAL=ok
  log "pushing beads"
  if ! push_beads; then
    log "warning: bd dolt push failed; the code is pushed, the beads are not"
  fi

  finish ok "$new_sha" "$SUMMARY"
}
