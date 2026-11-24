#!/usr/bin/env bash
# Stands in for `claude -p` in the entrypoint tests. FAKE_CLAUDE_MODE picks the behaviour;
# the stream-json output comes from real CLI captures in fixtures/.
printf '%s\0' "$@" > /out/claude-args
env > /out/claude-env
case "${FAKE_CLAUDE_MODE:-edit}" in
  edit)      echo "hello" >> README.md; cat /fixtures/ok.jsonl ;;
  commit)    echo "hello" >> README.md; git add -A; git commit -qm "agent commit"; cat /fixtures/ok.jsonl ;;
  noop)      cat /fixtures/ok.jsonl ;;
  db)        psql -v ON_ERROR_STOP=1 -Atc "CREATE EXTENSION postgis" -c "SELECT postgis_lib_version()" \
               > /out/db 2>&1; echo "hello" >> README.md; cat /fixtures/ok.jsonl ;;
  bad_token) cat /fixtures/invalid_token.jsonl; exit 1 ;;
  max_turns) echo "half" >> README.md; cat /fixtures/max_turns.jsonl; exit 1 ;;
  plan)      cat /fixtures/plan_limit.from-source.jsonl; exit 1 ;;
  crash)     echo "segfault-ish" >&2; exit 139 ;;
  long)      echo "x" >> README.md
             summary="$(for i in $(seq 1 3000); do printf 'é"\n'; done)"
             jq -cn --arg r "$summary" '{type:"result",subtype:"success",is_error:false,result:$r}' ;;
esac
