#!/usr/bin/env bash
# Stands in for `claude -p` in the wavework pipeline tests. The first argument after -p is the
# prompt; FAKE_T2T and FAKE_NT pick what text-to-task and next-task do.
prompt="$2"
printf '%s\0' "$@" >> /out/claude-args
result() {  # result <text> [is_error]
  jq -cn --arg r "$1" --argjson e "${2:-false}" '{type:"result",subtype:"success",is_error:$e,num_turns:3,result:$r}'
}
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
      nothing) echo closed > /tmp/fake-epic-status; result "Nothing to change; epic closed." ;;
      stopped) result "Stopped: child e2e-x1.1 is blocked." ;;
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
    esac ;;
  *) result "unexpected prompt" true ;;
esac
