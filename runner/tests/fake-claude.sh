#!/usr/bin/env bash
# Stands in for `claude -p` in the entrypoint tests. FAKE_CLAUDE_MODE picks the behaviour;
# the stream-json output comes from real CLI captures in fixtures/.
# The prompt comes in on stdin (`claude -p` without a prompt argument), never as an argument.
# /out/claude-args keeps the old layout for the tests: -p, the prompt, the other arguments.
[ "$1" = -p ] && [ "${2:0:2}" = -- ] || { echo "fake claude: the prompt must come on stdin" >&2; exit 2; }
prompt="$(cat)"
printf '%s' "$prompt" > /out/claude-prompt
printf '%s\0' "$@" > /out/claude-argv
printf '%s\0' "$1" "$prompt" "${@:2}" > /out/claude-args
env > /out/claude-env
# The credential as Claude Code reads it from CLAUDE_CODE_{OAUTH_TOKEN,API_KEY}_FILE_DESCRIPTOR.
for var in CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR; do
  [ -z "${!var:-}" ] || printf '%s=%s' "$var" "$(cat "/proc/self/fd/${!var}")" > /out/claude-credential
done
case "${FAKE_CLAUDE_MODE:-edit}" in
  edit)      echo "hello" >> README.md; cat /fixtures/ok.jsonl ;;
  commit)    echo "hello" >> README.md; git add -A; git commit -qm "agent commit"; cat /fixtures/ok.jsonl ;;
  noop)      cat /fixtures/ok.jsonl ;;
  # New files beside and among those a setup script left.
  newfiles)  echo "x = 1" > config/settings.py; echo more > node_modules/more.js; cat /fixtures/ok.jsonl ;;
  # Leaves Git repositories in the tree: made here (without and with commits, one inside the other,
  # one with a space), and a clone of something else.
  nested|nested_max_turns)
             echo "hello" >> README.md
             git init -q demo; echo 1 > demo/app.txt; git init -q demo/inner; echo 2 > demo/inner/lib.txt
             git init -q "sp ace"; echo 3 > "sp ace/f.txt"; git -C "sp ace" add -A; git -C "sp ace" commit -qm x
             git clone -q /remote/repo.git reference
             [ "$FAKE_CLAUDE_MODE" = nested ] || { cat /fixtures/max_turns.jsonl; exit 1; }
             cat /fixtures/ok.jsonl ;;
  # Someone pushes to the work branch while the agent works: another file, or the same line.
  moved|moved_conflict|moved_resolve)
             git clone -q -b "$TASKPOD_WORK_BRANCH" /remote/repo.git /tmp/other
             if [ "$FAKE_CLAUDE_MODE" != moved_conflict ]; then echo r > /tmp/other/review.txt; else echo "bye" >> /tmp/other/README.md; fi
             git -C /tmp/other add -A; git -C /tmp/other commit -qm "from a reviewer"
             git -C /tmp/other push -q origin HEAD
             if [ "$FAKE_CLAUDE_MODE" = moved_resolve ]; then printf '# Test repo\nfrom main\nfrom the PR\n' > README.md
             else echo "hello" >> README.md; fi
             cat /fixtures/ok.jsonl ;;
  workflow)  mkdir -p .github/workflows; echo "on: push" > .github/workflows/ci.yml; git add -A; git commit -qm "ci"
             echo "hello" >> README.md; cat /fixtures/ok.jsonl ;;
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
  # Leaves failing Git hooks behind: a pre-commit hook, and a husky-style core.hooksPath whose
  # prepare-commit-msg (not skipped by --no-verify) and pre-push hooks fail too.
  hooks)     echo "hello" >> README.md
             printf '#!/bin/sh\necho pre-commit failed >&2\nexit 1\n' > .git/hooks/pre-commit
             mkdir -p .husky/_
             for h in pre-commit prepare-commit-msg commit-msg pre-push; do
               printf '#!/bin/sh\necho %s failed >&2\nexit 1\n' "$h" > ".husky/_/$h"
             done
             chmod +x .git/hooks/pre-commit .husky/_/*
             git config core.hooksPath .husky/_
             cat /fixtures/ok.jsonl ;;
  # A git command killed with the agent leaves index.lock behind.
  lock)      echo "hello" >> README.md; : > .git/index.lock; cat /fixtures/ok.jsonl ;;
  # Commits, edits on, and leaves index.lock held by a process named git that outlives the
  # session (its own session): the runner's own `git add` then fails after the agent's success.
  busy_lock) echo "hello" >> README.md; git add -A; git commit -qm "agent commit"
             echo "more" > more.txt
             mkdir -p /tmp/busy && cp "$(command -v sleep)" /tmp/busy/git
             setsid /tmp/busy/git 600 < /dev/null > /dev/null 2>&1 &
             : > .git/index.lock; cat /fixtures/ok.jsonl ;;
  long)      echo "x" >> README.md
             summary="$(for i in $(seq 1 3000); do printf 'é"\n'; done)"
             jq -cn --arg r "$summary" '{type:"result",subtype:"success",is_error:false,result:$r}' ;;
esac
