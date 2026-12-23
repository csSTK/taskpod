#!/usr/bin/env bash
# Stands in for `claude -p` in the wavework pipeline tests. The prompt comes in on stdin, never
# as an argument; /out/claude-args records it after -p, as the tests read it. FAKE_T2T and
# FAKE_NT pick what text-to-task and next-task do.
[ "$1" = -p ] && [ "${2:0:2}" = -- ] || { echo "fake claude: the prompt must come on stdin" >&2; exit 2; }
prompt="$(cat)"
printf '%s\0' "$1" "$prompt" "${@:2}" >> /out/claude-args
result() {  # result <text> [is_error]
  jq -cn --arg r "$1" --argjson e "${2:-false}" '{type:"result",subtype:"success",is_error:$e,num_turns:3,result:$r}'
}
bead() {  # bead <id> <parent> <type> <status> [<blocker>...]: one bead in fake-bd.sh's store
  local id="$1" parent="$2" type="$3" status="$4"; shift 4
  mkdir -p /tmp/fake-bd
  jq -cn --arg id "$id" --arg p "$parent" --arg t "$type" --arg s "$status" --args \
    '{id:$id, title:("Bead " + $id), status:$s, issue_type:$t}
     + (if $p == "" then {} else {parent:$p} end)
     + {dependencies: ([$ARGS.positional[] | {id:., status:"open", dependency_type:"blocks"}]
         + (if $p == "" then [] else [{id:$p, dependency_type:"parent-child"}] end))}' "$@" \
    > "/tmp/fake-bd/$id.json"
  # bd show reports each blocker's current status.
  local f
  for f in /tmp/fake-bd/*.json; do
    jq -c --slurpfile all <(cat /tmp/fake-bd/*.json) \
      '.dependencies |= map(. as $d | ($all | map(select(.id == $d.id)) | .[0].status) as $s | if $s then .status = $s else . end)' \
      "$f" > "$f.next" && mv "$f.next" "$f"
  done
}
store_close() {  # store_close <id>...: what a finished next-task(-beads) leaves in beads
  local id
  for id in "$@"; do jq -c '.status = "closed"' "/tmp/fake-bd/$id.json" > /tmp/fake-bd.next && mv /tmp/fake-bd.next "/tmp/fake-bd/$id.json"; done
}
case "$prompt" in
  "/next-task-beads "*)
    # Builds the given beads, unless FAKE_NTB=stopped.
    [ "${FAKE_NTB:-push}" = push ] || { result "Stopped: ${prompt#/next-task-beads } needs a decision."; exit 0; }
    read -ra ids <<<"${prompt#/next-task-beads }"
    echo "${ids[*]}" >> README.md && git add -A && git commit -qm "Blockers (${ids[*]})" && git push -q origin HEAD:main
    store_close "${ids[@]}"
    result "Beads ${ids[*]} are done."; exit 0 ;;
  "/next-task "*)
    # Store mode: implements and closes the epic's open tasks, then the epic. Stops on a child epic,
    # as the next-task skill does. FAKE_NT=stop-sub: a sub-epic (not e2e-x1) stops without closing.
    if [ -d /tmp/fake-bd ]; then
      e="${prompt#/next-task }"
      # FAKE_NT=parent-<mode>: the sub-epics finish and push, then the parent's session does <mode>.
      case "${FAKE_NT:-}" in parent-*) if [ "$e" = e2e-x1 ]; then FAKE_NT="${FAKE_NT#parent-}"; else FAKE_NT=push; fi ;; esac
      if [ "${FAKE_NT:-push}" = stop-sub ] && [ "$e" != e2e-x1 ]; then result "Stopped: child ${e}.1 is blocked."; exit 0; fi
      kids="$(jq -r --arg e "$e" 'select(.parent == $e and .status != "closed") | "\(.id) \(.issue_type)"' /tmp/fake-bd/*.json)"
      cut -d' ' -f1 <<<"$kids" | tr '\n' ' ' >> /out/nt-open-kids; echo >> /out/nt-open-kids
      if [ "${FAKE_NT:-push}" = commit-one ]; then
        # Commits the first child in the epic's worktree as wavework does, then the plan limit.
        git worktree add -q -b "epic/${e}" "../repo-${e}" && cd "../repo-${e}" && echo one > one.txt \
          && git add -A && git commit -qm "Bead one (${e}.1)" && echo half > two.txt
        cat /fixtures/plan_limit.from-source.jsonl; exit 1
      fi
      if [ "${FAKE_NT:-push}" = gate ]; then
        # Every open child committed in the epic's worktree, then a stop at the final checks.
        git worktree add -q -b "epic/${e}" "../repo-${e}" && cd "../repo-${e}" || exit 1
        for id in $(cut -d' ' -f1 <<<"$kids"); do echo "$id" > "$id.txt" && git add -A && git commit -qm "Bead (${id})"; done
        result "Stopped: the full test run failed on 2 flaky tests."; exit 0
      fi
      if [ "${FAKE_NT:-push}" = commit-all ]; then
        # Every child committed in order, then the plan limit before the beads are closed.
        for n in 1 2; do echo "$n" > "bead$n.txt" && git add -A && git commit -qm "Bead $n (${e}.$n)"; done
        git push -q origin HEAD:main; cat /fixtures/plan_limit.from-source.jsonl; exit 1
      fi
      if [ "${FAKE_NT:-push}" = stopped ]; then result "Stopped: the frontend checks cannot run here."; exit 0; fi
      if grep -q ' epic$' <<<"$kids"; then result "Stopped: ${e} has epics as children."; exit 0; fi
      echo "$e" >> README.md && git add -A && git commit -qm "Implement ${e}" && git push -q origin HEAD:main
      # shellcheck disable=SC2046
      store_close $(cut -d' ' -f1 <<<"$kids") "$e"
      result "Epic ${e} is done."; exit 0
    fi ;;
esac
case "$prompt" in
  "/text-to-task "*)
    case "${FAKE_T2T:-epic}" in
      epic)      echo "e2e-x1" > /tmp/fake-epic
                 jq -cn '[{id:"e2e-x1.1",title:"Discount line",status:"open",dependencies:[{depends_on_id:"e2e-x1",type:"parent-child"}]},
                          {id:"e2e-x1.2",title:"Round prices",status:"open",dependencies:[]},
                          {id:"e2e-x1.3",title:"Cart discount",status:"open",
                           dependencies:[{depends_on_id:"e2e-x1.1",type:"blocks"},{depends_on_id:"e2e-x1.2",type:"blocks"}]}]' \
                   > /tmp/fake-beads.json
                 result $'Created the epic.\nTASKPOD_EPIC e2e-x1' ;;
      # Bead stores for fake-bd.sh: <id> <parent> <type> <status> [<blocker>...]
      nested)    bead e2e-x1 "" epic open; bead e2e-x1.1 e2e-x1 epic open; bead e2e-x1.2 e2e-x1 epic open
                 bead e2e-x1.1.1 e2e-x1.1 task open e2e-x1.2.1   # so e2e-x1.2 has to run first
                 bead e2e-x1.2.1 e2e-x1.2 task open
                 result $'Created the epics.\nTASKPOD_EPIC e2e-x1' ;;
      mixed)     bead e2e-x1 "" epic open; bead e2e-x1.1 e2e-x1 epic open; bead e2e-x1.1.1 e2e-x1.1 task open
                 bead e2e-x1.2 e2e-x1 task open e2e-x1.1.1
                 result $'Created the epics.\nTASKPOD_EPIC e2e-x1' ;;
      blocked)   bead e2e-x1 "" epic open; bead e2e-x1.1 e2e-x1 task open e2e-zz.4; bead e2e-x1.2 e2e-x1 task open
                 bead e2e-zz.4 e2e-zz task open e2e-zz.3 e2e-zz.2; bead e2e-zz.3 e2e-zz task open
                 bead e2e-zz.2 e2e-zz task closed
                 result $'Created the epic.\nTASKPOD_EPIC e2e-x1' ;;
      outer-epic) bead e2e-x1 "" epic open; bead e2e-x1.1 e2e-x1 task open e2e-zz; bead e2e-zz "" epic open
                 result $'Created the epic.\nTASKPOD_EPIC e2e-x1' ;;
      loop)      bead e2e-x1 "" epic open; bead e2e-x1.1 e2e-x1 task open e2e-zz.1; bead e2e-x1.2 e2e-x1 task open
                 bead e2e-zz.1 e2e-zz task open e2e-x1.2
                 result $'Created the epic.\nTASKPOD_EPIC e2e-x1' ;;
      chain)     bead e2e-x1 "" epic open; bead e2e-x1.1 e2e-x1 task open; bead e2e-x1.2 e2e-x1 task open e2e-x1.1
                 result $'Created the epic.\nTASKPOD_EPIC e2e-x1' ;;
      two)       bead e2e-x1 "" epic open; bead e2e-x1.1 e2e-x1 task open; bead e2e-x1.2 e2e-x1 task open
                 result $'Created the epic.\nTASKPOD_EPIC e2e-x1' ;;
      questions) result $'The request is unclear.\nTASKPOD_QUESTIONS ["Which PDF?","Which date format?"]' ;;
      options)   q='[{"id":"maps-app","question":"Which maps app should `mapsUrl` open?","options":[{"label":"Google Maps","recommended":true},{"label":"Apple Maps"}]},"Anything else?"]'
                 result "Two decisions are open.
\`TASKPOD_QUESTIONS $q\`" ;;
      empty)     result $'Unclear.\nTASKPOD_QUESTIONS []' ;;
      long)      q="$(jq -cn '[range(0;60) | "Question \(.): " + ("x" * 100)]')"
                 result "Unclear.
TASKPOD_QUESTIONS $q" ;;
      garbled)   result $'I did something else.' ;;
      plan)      cat /fixtures/plan_limit.from-source.jsonl; exit 1 ;;
    esac ;;
  "/next-task "*)
    case "${FAKE_NT:-push}" in
      push)    echo "discount" >> README.md && git add -A && git commit -qm "Add discount (e2e-x1.1)" \
                 && git push -q origin HEAD:main && echo closed > /tmp/fake-epic-status
               result "Epic e2e-x1 is done and pushed to main." ;;
      # Commits in the epic's worktree and closes the epic, but never pushes.
      unpushed) git worktree add -q -b epic/e2e-x1 ../repo-e2e-x1 && cd ../repo-e2e-x1 && echo one > one.txt \
                 && git add -A && git commit -qm "One (e2e-x1.1)" && echo closed > /tmp/fake-epic-status
               result "Epic e2e-x1 is done." ;;
      nothing) echo closed > /tmp/fake-epic-status; result "Nothing to change; epic closed." ;;
      stopped) result "Stopped: child e2e-x1.1 is blocked." ;;
      needs)   result "Stopped: two ways are possible. $(printf 'x%.0s' {1..5000})"$'\n`TASKPOD_NEEDS decision: Keep the old API or drop it?`' ;;
      plan)    cat /fixtures/plan_limit.from-source.jsonl; exit 1 ;;
      # Two waves of implementer sub-agents in stream-json (fixture), then the push; the children
      # are closed in beads afterwards.
      waves)   echo "discount" >> README.md && git add -A && git commit -qm "Add discount line (e2e-x1.1)" \
                 && git push -q origin HEAD:main && echo closed > /tmp/fake-epic-status
               jq -c '.[].status = "closed"' /tmp/fake-beads.json > /tmp/fake-beads.next && mv /tmp/fake-beads.next /tmp/fake-beads.json
               cat /fixtures/next_task_waves.from-source.jsonl ;;
      # One wave pushed to the local origin, the next one half written, then the plan limit.
      partial) echo "wave one" >> README.md && git add -A && git commit -qm "Wave 1 (e2e-x1.1)" \
                 && git push -q origin HEAD:main && echo "wave two, unfinished" > wave2.txt
               cat /fixtures/plan_limit.from-source.jsonl; exit 1 ;;
      # One wave pushed, then the next epic built in its own worktree (as wavework does): one
      # child committed there, the next half written, then the plan limit before the epic's push.
      worktree) echo "wave one" >> README.md && git add -A && git commit -qm "Wave 1 (e2e-x1.1)" \
                 && git push -q origin HEAD:main && git worktree add -q -b epic/e2e-x2 ../repo-e2e-x2 \
                 && cd ../repo-e2e-x2 && echo "child one" > child1.txt && git add -A \
                 && git commit -qm "Child one (e2e-x2.1)" && echo "child two, unfinished" > child2.txt
               cat /fixtures/plan_limit.from-source.jsonl; exit 1 ;;
    esac ;;
  *) result "unexpected prompt" true ;;
esac
