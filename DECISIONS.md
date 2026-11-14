# Decisions

Choices made where BUILD_SPEC.md is silent, and results of the "verify" / "confirm" items.
Newest milestone first.

## M1

**Acceptance: all 9 M1 tests pass** (8 test functions in `tests/e2e/test_m1.py`, tests 1 and 2
combined) on 2026-11-14. Setup: kind v0.33.0, Kubernetes v1.37.0, isolation `plain`, Claude Code
2.1.311, GitHub App `taskpod-dev-csstk` on `csSTK/taskpod-e2e`. Runtime 8 min 17 s.

### Verified against the real Claude Code CLI (2.1.311, 2026-11-14)

- **Flags.** `-p`, `--output-format stream-json`, `--verbose`, `--dangerously-skip-permissions`
  are in `claude --help`. `--max-turns` is not listed in `--help` but is accepted and enforced:
  a run with `--max-turns 1` ended with a `result` event `subtype: "error_max_turns"`,
  `terminal_reason: "max_turns"`.
- **`--bare`** reads only `ANTHROPIC_API_KEY` or `apiKeyHelper` ("OAuth and keychain are never
  read"), which confirms the spec's rule not to use it.
- **Invalid token.** With a wrong `CLAUDE_CODE_OAUTH_TOKEN` the CLI retries, then ends with a
  `result` event that has `is_error: true`, `api_error_status: 401` and
  `subtype: "success"`. The subtype alone is therefore not enough. The mapping uses
  `is_error` and `api_error_status`.
- **Result mapping** (`runner/result.jq`), taken from the last `result` event:
  `error_max_turns` → `max_turns`; not `is_error` → `ok`; 401/403 → `token_rejected`;
  429, or a `rate_limit_event` with `status: "rejected"`, or "usage limit" in the text →
  `plan_limit`; anything else → `error`. The captures are in `runner/tests/fixtures/`, with local
  paths and account usage numbers removed.
- **`plan_limit` is not confirmed yet.** No real limit hit was available.
  `plan_limit.synthetic.jsonl` follows the shape of the real events (`rate_limit_event` was
  seen in a successful run with `status: "allowed"`). Capture a real one when it happens and
  replace the synthetic fixture.
- **Env var names.** `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` and `DISABLE_AUTOUPDATER` were
  set on the captured runs without error. They are not yet checked against the settings
  reference page; the egress test in M3 will show whether other hosts are still contacted.

### Orchestrator

- **No web app in M1.** The spec puts the UI and API in M2. M1 ships the reconcile loop
  (`taskpod worker`) and the CLI (`submit`, `show`, `seed-user`, `migrate`). FastAPI is added in
  M2.
- **`taskpod submit` writes to Postgres directly**, and is run inside the orchestrator pod with
  `kubectl exec`. It applies the same checks the API will apply (`no_token`,
  `repo_not_allowed`).
- **`taskpod seed-user`** stands in for the "manually created Secret" in M1. It encrypts the
  token with the vault exactly as `PUT /api/me/token` will, so tokens seeded in M1 keep working.
  The token is read from stdin or a file, never from argv.
- **Kubernetes client.** The official synchronous client, with each call run in a worker
  thread (`k8s/cluster.py`). All calls go through that one class so tests can use a fake.
- **Log streaming** reads the pod log with timestamps every tick and stores lines newer than
  the last stored `runner` event. This is simple and restart-safe. Its cost grows with log
  length; if that becomes a problem, switch to `sinceTime` or a follow stream.
- **Live log content.** The entrypoint prints short, readable lines (assistant text, tool
  calls, stage markers) and keeps the full stream-json in `/work/claude.jsonl` inside the pod.
- **Redaction without the plaintext.** The loop does not decrypt tokens to redact logs.
  Pattern rules cover both tokens: `sk-ant-…` (spec), and GitHub `ghs_`/`ghp_`/`github_pat_`
  (added). Failure details and all orchestrator logs also go through redaction.
- **`tasks.summary` column added.** The task page shows the runner's summary (section 15), and
  the PR body uses it. The data model in section 7 had no column for it.
- **Extra settings:** `TASKPOD_SYSTEM_NAMESPACE` (default `taskpod-system`),
  `TASKPOD_GIT_TOKEN_REFRESH_SECONDS` (default 2700 = 45 min; set low by the refresh test),
  `TASKPOD_RECONCILE_INTERVAL_SECONDS` (default 5), `TASKPOD_GIT_AUTHOR_NAME` / `_EMAIL`.
- **Cleanup is in the reconcile loop, not a CronJob.** Every tick deletes Jobs and per-task
  Secrets that no `starting`/`running` task owns. This covers the "older than timeout + 15
  min" rule (a non-live Secret is removed at once) and never touches a live one. Remote branch
  cleanup and the `needs_input` expiry follow in M4, in the same place, since the loop already
  holds the DB and GitHub App credentials.
- **Timeouts vs. a pod killed by the deadline.** If the pod has ended without a result but the
  Job has no condition yet, the loop waits a tick. A deadline kill is then reported as
  `timeout`, not `pod_error`.
- **Image pull errors** (`ErrImagePull`, `ImagePullBackOff`, …) fail the task with `pod_error`
  right away, rather than waiting for the deadline.
- **Runner result `error`** maps to `pod_error`, with the runner's summary as the detail.
- **PR creation is idempotent.** Before creating a PR the client looks for an open PR with the
  same head, so a restart between creating the PR and saving its URL does not open a second
  one.
- **PR token** asks for `pull_requests: write` plus `contents: read`.
- **Isolation lookup** needs a read-only ClusterRole on `runtimeclasses`, since RuntimeClass is
  cluster-scoped. This is the only cluster-wide right.

### Runner

- **Token variant.** M1 uses the single-container variant: the Git token is a mounted file that
  the agent container can read. The init-container variant (section 11) is not built.
- **Credential helper** is scoped to `https://<git host>` and reads `/secrets/git/token` on
  every call. The token never enters a URL or git config. A test checks that a changed token
  file is picked up.
- **Agent commits are kept.** If the agent commits despite the instructions, those commits are
  pushed; uncommitted changes go into one more commit with the `Task:` trailer.
- **Test hooks.** `TASKPOD_GIT_REMOTE_URL`, `TASKPOD_TERMINATION_LOG`, `TASKPOD_WORKDIR`,
  `TASKPOD_PROMPT_FILE`, `TASKPOD_GIT_TOKEN_FILE` and `TASKPOD_LIB_DIR` override paths, so the
  entrypoint can be tested in Docker against a local bare repository. The orchestrator never
  sets them.
- **Claude Code version** is pinned with the `CLAUDE_CODE_VERSION` build arg (2.1.311) and
  recorded as the image label `io.taskpod.claude-code-version`.

### Dev install

- `deploy/dev/` holds plain manifests for kind, used until the Helm chart exists (M3). The
  sandbox namespace enforces the `restricted` Pod Security Standard already.
- `tests/e2e/kind-up.sh` builds both images, loads them into kind, generates the master key
  and Postgres password once (kept across re-runs), and seeds one user.
