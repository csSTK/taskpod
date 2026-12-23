#!/usr/bin/env bash
# Stands in for `claude -p` in the factory pipeline tests. The prompt's first word picks the
# behaviour: FAKE_<WORD> (e.g. /plan -> FAKE_PLAN), default "edit". Each call is recorded in
# /out/claude-args (-p, the prompt, the other arguments), as the wavework tests read it.
[ "$1" = -p ] && [ "${2:0:2}" = -- ] || { echo "fake claude: the prompt must come on stdin" >&2; exit 2; }
prompt="$(cat)"
printf '%s\0' "$1" "$prompt" "${@:2}" >> /out/claude-args
result() {  # result <text> [is_error]
  jq -cn --arg r "$1" --argjson e "${2:-false}" '{type:"result",subtype:"success",is_error:$e,num_turns:2,result:$r}'
}
word="${prompt%% *}"; word="${word#/}"; word="${word%%$'\n'*}"
var="FAKE_$(printf '%s' "$word" | tr '[:lower:]-' '[:upper:]_')"
case "${!var:-edit}" in
  edit)      echo "from ${word}" >> README.md; result "Edited README.md in ${word}." ;;
  commit)    echo "from ${word}" > "${word}.txt"; git add -A; git commit -qm "${word} (bead-1)"
             result "Committed ${word}." ;;
  push)      echo "from ${word}" > "${word}.txt"; git add -A; git commit -qm "${word}"
             git push -q origin "HEAD:${TASKPOD_BASE_BRANCH}"; result "Pushed ${word}." ;;
  rewrite)   echo "from ${word}" > "${word}.txt"; git add -A; git commit -q --amend -m "${word}"; result "Rewrote." ;;
  worktree)  git worktree add -q -b "feature/${word}" "../wt-${word}" && echo wip > "../wt-${word}/wip.txt"
             cat /fixtures/max_turns.jsonl; exit 1 ;;
  output)    result $'Planned.\nTASKPOD_OUTPUT epic-42' ;;
  nooutput)  result "Planned, forgot the marker." ;;
  questions) result $'Unclear.\nTASKPOD_QUESTIONS [{"id":"db","question":"Which database?","options":[{"label":"Postgres","recommended":true},{"label":"SQLite"}]}]' ;;
  noop)      result "Nothing to do." ;;
  half)      echo "half" >> README.md; cat /fixtures/max_turns.jsonl; exit 1 ;;
  *)         echo "fake claude: unknown mode ${!var}" >&2; exit 2 ;;
esac
