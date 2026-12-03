#!/usr/bin/env bash
# Stands in for `claude -p` in the entrypoint tests. FAKE_CLAUDE_MODE picks the behaviour;
# the stream-json output comes from real CLI captures in fixtures/.
printf '%s\0' "$@" > /out/claude-args
env > /out/claude-env
case "${FAKE_CLAUDE_MODE:-edit}" in
  edit)      echo "hello" >> README.md; cat /fixtures/ok.jsonl ;;
  commit)    echo "hello" >> README.md; git add -A; git commit -qm "agent commit"; cat /fixtures/ok.jsonl ;;
  noop)      cat /fixtures/ok.jsonl ;;
  # A merge fix: resolve the conflict in README.md, leave concluding the merge to the runner.
  resolve)   printf '# Test repo\nfrom main\nfrom the PR\n' > README.md; cat /fixtures/ok.jsonl ;;
  # A merge fix: resolve and conclude the merge itself.
  resolve_commit) printf '# Test repo\nfrom main\nfrom the PR\n' > README.md; git add -A
             git commit -q --no-edit; cat /fixtures/ok.jsonl ;;
  # A merge fix that gives up: aborts the merge and edits instead.
  abort)     git merge --abort; echo "other" > other.txt; cat /fixtures/ok.jsonl ;;
  usage)     echo "hello" >> README.md; cat /fixtures/usage.from-source.jsonl ;;
  db)        psql -v ON_ERROR_STOP=1 -Atc "CREATE EXTENSION postgis" -c "SELECT postgis_lib_version()" \
               > /out/db 2>&1
             psql -Atc "SELECT name || '|' || current_setting(name) FROM pg_settings WHERE name IN
               ('fsync','full_page_writes','synchronous_commit','wal_level','max_wal_senders',
                'max_wal_size','temp_file_limit')" > /out/db-settings 2>&1
             echo "hello" >> README.md; cat /fixtures/ok.jsonl ;;
  bad_token) cat /fixtures/invalid_token.jsonl; exit 1 ;;
  max_turns) echo "half" >> README.md; cat /fixtures/max_turns.jsonl; exit 1 ;;
  plan)      cat /fixtures/plan_limit.from-source.jsonl; exit 1 ;;
  crash)     echo "segfault-ish" >&2; exit 139 ;;
  # Writes its result, then never exits (as with a pending ScheduleWakeup).
  hang)      echo "hello" >> README.md; cat /fixtures/ok.jsonl; sleep 600 ;;
  # Exits, but leaves a background process holding its stdout (a run_in_background shell).
  orphan)    echo "hello" >> README.md; sleep 600 & cat /fixtures/ok.jsonl ;;
  # Hangs without ever writing a result: only the Job deadline may stop that.
  silent)    echo "hello" >> README.md; head -n 1 /fixtures/ok.jsonl; sleep 8; cat /fixtures/ok.jsonl ;;
  # Works on, and never finishes: only the time limit or SIGTERM ends it.
  slow)      echo "half done" >> README.md; echo "new" > new-file.txt; head -n 1 /fixtures/ok.jsonl
             touch /out/claude-started; sleep 600 ;;
  scope)     echo "stray edit" >> README.md
             jq -cn --arg r $'I read README.md.\nTASKPOD_SCOPE {"reply":"Which `README` section?","options":[{"label":"Top","recommended":true}],"draft":{"title":"Docs"}}' \
               '{type:"result",subtype:"success",is_error:false,num_turns:2,result:$r}' ;;
  long)      echo "x" >> README.md
             summary="$(for i in $(seq 1 3000); do printf 'é"\n'; done)"
             jq -cn --arg r "$summary" '{type:"result",subtype:"success",is_error:false,result:$r}' ;;
esac
