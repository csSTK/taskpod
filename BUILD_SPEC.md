# Taskpod: Build Spec (v1)

Status: draft for implementation. Product name: Taskpod. All identifiers (namespaces, env vars, CLI, chart) use `taskpod`.

This file is the single source of truth for building v1. It is written so that a coding agent or a developer can implement it milestone by milestone. Each milestone has acceptance tests; a milestone is done only when all of its tests pass.

---

## 1. Purpose

A self-hosted service for one team. A user submits a task (usually the text of a Jira ticket) for a Git repository. The service starts an isolated sandbox pod on Kubernetes, runs a headless Claude Code session in it against that repository, pushes the result as a branch and opens a pull request.

Each task runs with the Claude credentials of the user who submitted it.

### Goals for v1

- Installable on any conformant Kubernetes cluster (1.27+) with one `helm install`.
- One install serves one team.
- Web task page with login, per-user token storage, task list and live log.
- One sandbox pod per task, deleted after the task.
- Output is always a pull request, never a direct push to a protected branch.

### Non-goals for v1

- Several teams in one install (run one install per team instead).
- Billing, quotas across teams, usage reports.
- Any hosted or multi-customer offering.
- Jira webhook intake (planned for v1.1; the API must not block it).
- Interactive sessions. Tasks are one-shot.

---

## 2. Usage restrictions (must ship with the product)

The following notice must be shown in three places: the README, the Helm install notes (`NOTES.txt`), and a one-time confirmation screen at each user's first login. The first-login confirmation is stored (see `users.accepted_notice_at`).

> This tool is for one team or one person per installation.
> Each user signs in with their own Claude seat and saves only their own token.
> Sharing one token between people is not allowed.
> Offering this tool as a hosted service to third parties is prohibited by its licence and, as we understand them, by Anthropic's terms for subscription logins.

Open items for the project owner, not for the implementer:

- Check the last sentence against Anthropic's current terms before release.
- Choose a licence that actually forbids hosted use. Standard permissive licences (MIT, Apache-2.0) do not.

---

## 3. Architecture

```
 Task page (browser)
        |
        v
 +---------------------------+        +----------------------------+
 | Orchestrator (API + UI)   |        | Sandbox namespace          |
 |  - auth (OIDC / local)    | create |  Job -> Pod (runner image) |
 |  - task log (Postgres)    |------->|   clone -> claude -p ->    |
 |  - token vault (Secrets)  |  Job   |   commit -> push branch    |
 |  - Git host client        |        |                            |
 +---------------------------+        +-------------+--------------+
        |                                           |
        | open PR via API                           | HTTPS via egress proxy
        v                                           v
     Git host  <------------------------------  allowlisted hosts only
                                                (Anthropic, Git host)
```

Components:

| Component | Runs as | Responsibility |
| --- | --- | --- |
| Orchestrator | Deployment in namespace `taskpod-system` | API, task page, auth, creates and watches Jobs, opens PRs |
| Postgres | StatefulSet in `taskpod-system` (or external) | Task log and user records. Never stores tokens in clear text |
| Token vault | Kubernetes Secrets in `taskpod-system` | One Secret per user, value encrypted by the orchestrator |
| Sandbox | Job in namespace `taskpod-sandbox` | One per task. Runs the runner image |
| Egress proxy | Deployment in `taskpod-system` | Forward proxy with a host allowlist; the only way out of the sandbox |
| Preflight | Helm hook Job | Checks the cluster and writes a report |
| Cleanup | CronJob | Removes leftovers and expired tasks |

Two namespaces are mandatory. The orchestrator's service account may create Jobs, Secrets and read Pod logs only in `taskpod-sandbox`.

---

## 4. Tech stack

Chosen for v1: **Python 3.12**.

- Web framework: FastAPI, served by uvicorn.
- Kubernetes: official `kubernetes` Python client (async variant acceptable).
- Database: Postgres 16 via SQLAlchemy 2 (async) and Alembic migrations. Migrations only add (tables, and columns that are nullable or have a server default), so the previous release runs on the newer schema; `taskpod migrate` leaves a schema newer than its own as it is.
- Auth: Authlib for OIDC; `argon2-cffi` for local account passwords.
- Encryption: `cryptography` (AES-256-GCM).
- Git host API: `httpx`; GitHub first, behind a small interface so GitLab can follow.
- Task page: server-rendered templates (Jinja2) with HTMX. No separate front-end build.
- Tests: pytest; integration tests against `kind`.
- Packaging: one container image for the orchestrator, one for the runner, one Helm chart.

Why Python and not Rust: the service is I/O glue between HTTP, Postgres and the Kubernetes API, with no performance-critical path. Python keeps v1 small. A Rust rewrite (axum + kube-rs + sqlx) is possible later without changing this spec's API, data model or chart.

---

## 5. Repository layout

```
.
├── BUILD_SPEC.md
├── README.md
├── LICENSE
├── orchestrator/
│   ├── pyproject.toml
│   ├── requirements.txt        # locked packages of the image, with hashes
│   ├── Dockerfile
│   ├── alembic/
│   ├── src/taskpod/
│   │   ├── main.py            # app factory, routes
│   │   ├── config.py          # settings from env
│   │   ├── auth/              # oidc.py, local.py, sessions.py
│   │   ├── api/               # tasks.py, tokens.py, health.py
│   │   ├── ui/                # templates, static
│   │   ├── db/                # models.py, repo.py
│   │   ├── vault.py           # encrypt/decrypt, user Secrets
│   │   ├── k8s/               # jobs.py, watch.py, runtime.py
│   │   ├── git/               # base.py, github.py
│   │   └── worker.py          # reconcile loop
│   └── tests/
├── runner/
│   ├── Dockerfile
│   └── entrypoint.sh
├── preflight/
│   └── preflight.py
├── chart/taskpod/
│   ├── Chart.yaml
│   ├── values.yaml
│   └── templates/
└── tests/e2e/                 # kind-based end-to-end tests
```

---

## 6. Configuration

All orchestrator settings come from environment variables, set by the chart.

| Variable | Meaning | Default |
| --- | --- | --- |
| `TASKPOD_DATABASE_URL` | Postgres URL | from chart |
| `TASKPOD_MASTER_KEY` | 32-byte key, base64, for token encryption | generated at install |
| `TASKPOD_SESSION_SECRET` | Cookie signing key | generated at install |
| `TASKPOD_AUTH_MODE` | `oidc` or `local` | `local` |
| `TASKPOD_OIDC_ISSUER`, `TASKPOD_OIDC_CLIENT_ID`, `TASKPOD_OIDC_CLIENT_SECRET` | OIDC settings | empty |
| `TASKPOD_MODEL_AUTH` | `subscription`, `api_key`, `bedrock`, `vertex` | `subscription` |
| `TASKPOD_GIT_PROVIDER` | `github` (v1) | `github` |
| `TASKPOD_GIT_HOST` | Host name of the Git server | `github.com` |
| `TASKPOD_GIT_API_HOST` | Host of its API if different (`git.apiHost`); `api.<name>.ghe.com` is used without a path, others under `/api/v3` | the Git host |
| `TASKPOD_NETWORK_POLICIES` | The chart's `egress.networkPolicies`: sandboxes have no DNS, so no Job is created while the egress proxy's name does not resolve | `false` |
| `TASKPOD_GITHUB_APP_ID` | GitHub App used for all Git access (with `TASKPOD_GITHUB_APP_PRIVATE_KEY`); without both, the App created on the admin page (table `github_app`) | optional |
| `TASKPOD_GITHUB_APP_PRIVATE_KEY` | Private key of that App | required |
| `TASKPOD_MERGE_APP_ID`, `TASKPOD_MERGE_APP_PRIVATE_KEY` | Second App that merges and releases (`git.mergeApp`, section 9 "Merge App"); without both, the one created on the admin page (table `github_merge_app`), if any | optional |
| `TASKPOD_REQUIRE_RULESETS` | Start no task in a repository without the `claude/**` and tag rulesets (`git.requireRulesets`) | `false` |
| `TASKPOD_ALLOWED_REPOS` | Comma-separated `owner/name` patterns | required |
| `TASKPOD_SANDBOX_NAMESPACE` | Namespace for Jobs | `taskpod-sandbox` |
| `TASKPOD_RUNNER_IMAGE` | Runner image reference | from chart |
| `TASKPOD_RUNTIME_CLASS` | `auto`, a RuntimeClass name, or `none` | `auto` |
| `TASKPOD_TASK_TIMEOUT_SECONDS` | Hard limit per task, from the start of its container | `3600` |
| `TASKPOD_START_TIMEOUT_SECONDS` | How long a pod may take to start before its task fails | `1800` |
| `TASKPOD_MAX_TURNS` | Max agent turns per task | `80` |
| `TASKPOD_MAX_PARALLEL_PER_USER` | Running tasks per user | `2` |
| `TASKPOD_EGRESS_PROXY_URL` | Proxy URL injected into sandboxes | from chart |
| `TASKPOD_PIPELINE_DEFAULT` | `plain` or `wavework`; can be overridden per repo | `plain` |
| `TASKPOD_RUNNER_IMAGE_WAVEWORK` | Runner image for the `wavework` pipeline | from chart |
| `TASKPOD_REPO_PIPELINES` | JSON map `owner/name` to pipeline | `{}` |
| `TASKPOD_WAVEWORK_TIMEOUT_SECONDS` | Hard limit per task on the `wavework` pipeline | `3600` |
| `TASKPOD_WAVEWORK_MAX_PARALLEL_PER_USER` | Running `wavework` tasks per user | `1` |
| `TASKPOD_NEEDS_INPUT_DAYS` | Days a task may wait for answers before it is cancelled | `14` |
| `TASKPOD_BRANCH_RETENTION_DAYS` | Days before work branches of failed tasks without a PR are deleted | `7` |
| `TASKPOD_EVENT_RETENTION_DAYS` | Days after a task finishes before its `task_events` lines are deleted; `0` keeps them | `30` |
| `TASKPOD_PLAN_LIMIT_RETRY_SECONDS` | Pause after a plan limit hit when the runner reports no reset time | `3600` |
| `TASKPOD_TIMEOUT_MAX_RESUMES` | Automatic continuations after the time limit, when the run saved work; `0` fails the task at once | `1` |
| `TASKPOD_PLAN_LIMIT_MAX_RESUMES` | Automatic resumes per task after the plan limit; `0` fails the task at once | `6` |

Only `subscription` must be implemented in v1. The other `TASKPOD_MODEL_AUTH` values must be accepted by the config parser and fail with a clear "not implemented in v1" error, so the switch exists.

---

## 7. Data model

Postgres. All timestamps are UTC.

### `users`

| Column | Type | Notes |
| --- | --- | --- |
| `id` | uuid, pk | |
| `subject` | text, unique | OIDC `sub`, or local user name |
| `email` | text | |
| `display_name` | text | |
| `is_admin` | bool | first user becomes admin |
| `password_hash` | text, null | local mode only |
| `has_token` | bool | true when a vault Secret exists |
| `token_saved_at` | timestamptz, null | |
| `token_expires_at` | timestamptz, null | saved_at + 365 days, for the expiry warning |
| `accepted_notice_at` | timestamptz, null | usage notice confirmation |
| `notify_webhook` | text, null | webhook URL, AES-GCM under the master key (section 15.3) |
| `notify_webhook_host` | text, null | its host, the only part shown |
| `github_login` | text, null, unique | lower-case GitHub login for issue intake (section 15.4) |
| `auto_revise_since` | timestamptz, null | automatic revisions on since (section 9) |
| `auto_fix_ci_since` | timestamptz, null | fixing failing checks on since (section 9) |
| `jira_account` | text, null, unique | Jira account ID (or lower-case email) for Jira intake (section 15.4) |
| `disabled_at` | timestamptz, null | set by an admin: no login, no API, no new runs (section 14) |
| `created_at` | timestamptz | |

### `tasks`

| Column | Type | Notes |
| --- | --- | --- |
| `id` | uuid, pk | |
| `user_id` | uuid, fk users | submitter; also whose token is used |
| `ticket_key` | text, null | for example `SHOP-142` |
| `title` | text | |
| `prompt` | text | full task text given to Claude |
| `repo` | text | `owner/name` |
| `base_branch` | text | default `main` |
| `work_branch` | text | `claude/<ticket_key>-<short id>`, or `claude/task-<short id>` without a ticket key. Always unique per task |
| `pipeline` | text | `plain` or `wavework`, fixed when the task is created |
| `questions` | text, null | Latest round of questions from the pipeline; all rounds are in `task_events` |
| `answers` | text, null | Latest round of answers: JSON, one `{id, choice, note}` per question, or plain text; all rounds are in `task_events` |
| `status` | text | see section 9 |
| `failure_reason` | text, null | machine-readable code |
| `failure_detail` | text, null | human-readable |
| `attempt` | int | Starts at 1; incremented each time the task is requeued (answers, run again, revise, plan limit resume) |
| `resume_at` | timestamptz, null | Set while a `waiting` task is paused by the plan limit: when the loop queues it again |
| `plan_limit_resumes` | int | Automatic resumes after the plan limit so far; reset by Run again, answers, a revision and a merge fix |
| `job_name` | text, null | Job of the current attempt |
| `isolation` | text, null | `kata`, `gvisor`, `plain` |
| `pr_url` | text, null | |
| `commit_sha` | text, null | |
| `depends_on` | uuid, null, fk tasks | "Start after": the task this one waits for (same user and repository). Kept after the task is released |
| `pr_opened_at` | timestamptz, null | When Taskpod opened the pull request |
| `gate_failed` | bool | The PR was opened although the agent stopped at its final checks (section 9, "Draft pull requests") |
| `dismissed_at` | timestamptz, null | When the failed task was dismissed (section 9, "Dismiss"); cleared by a new attempt |
| `depends_pending` | text, null | `done` or `merged` while the task still waits for `depends_on`; cleared when it is released, started by hand or run again |
| `continue_branch` | text, null | Branch the next attempt starts from instead of `base_branch`; a revision sets it to `work_branch`, and so does a failed or paused run that pushed partial work (section 9) |
| `revised_at` | timestamptz, null | When the submitter last asked for a revision; review feedback up to then was already sent |
| `created_at`, `started_at`, `finished_at` | timestamptz | `started_at`: when the current attempt got its slot |

### `task_events`

Append-only log lines for the live log view.

| Column | Type |
| --- | --- |
| `id` | bigserial, pk |
| `task_id` | uuid, fk tasks |
| `at` | timestamptz |
| `stage` | text |
| `line` | text |

### `task_attempts`

One row per attempt of a task (section 9: submitted, answers, run again or continue, revise, plan limit resume), for the time and usage figures on the task page (section 15) and the metrics (section 17).

| Column | Type | Notes |
| --- | --- | --- |
| `id` | bigserial, pk | |
| `task_id` | uuid, fk tasks | unique with `attempt`; deleted with the task |
| `attempt` | int | `tasks.attempt` of this run |
| `trigger` | text | Why it started: `submitted`, `answers`, `run_again`, `continue`, `revise`, `plan_limit_resume` (`unknown` for attempts from before this table) |
| `queued_at` | timestamptz, null | When it was queued (a held or dependent task: when it was released or started) |
| `started_at` | timestamptz, null | When it got a slot (`queued` -> `starting`) |
| `pod_started_at` | timestamptz, null | When the runner container started |
| `ended_at` | timestamptz, null | When the runner container ended, or the attempt was otherwise ended (cancel, Job failure) |
| `end_reason` | text, null | The runner's result code (section 10.3), or `timeout`, `pod_error`, `cancelled`, a `failure_reason` when there was no result |
| `max_turns` | int, null | `TASKPOD_MAX_TURNS` the attempt ran with (per Claude Code session) |
| `sessions`, `turns`, `peak_turns` | int, null | Claude Code sessions, their turns summed, and the most turns of one session |
| `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens` | bigint, null | Summed over the sessions, sub-agents included |
| `cost_usd` | float, null | Claude Code's API-equivalent cost estimate (`total_cost_usd`). Not a bill: subscriptions are not charged per token |
| `models` | text, null | Comma-separated model ids |
| `usage_partial` | bool | The runner estimated the figures (a session ended without its result event) |

The usage columns are null when the pod ended without a result (unknown, not zero).

Tokens never appear in any table. Every line written to `task_events` passes through a redaction filter that masks the user's token, the Git token and anything matching `sk-ant-[A-Za-z0-9_-]+`.

---

## 8. HTTP API

JSON over HTTPS. Session cookie auth for the UI; the same endpoints back the pages. All endpoints except `/healthz`, `/readyz` and the login routes require a session.

| Method and path | Purpose |
| --- | --- |
| `GET /healthz`, `GET /readyz` | Liveness (503 when the reconcile loop has finished no step for 30 minutes) and readiness (Postgres) |
| `GET /auth/login`, `GET /auth/callback`, `POST /auth/logout` | OIDC flow |
| `POST /auth/local/login` | Local mode login |
| `GET /api/me` | Current user, `has_token`, `token_expires_at`, notice state |
| `POST /api/me/accept-notice` | Record the usage notice confirmation |
| `PUT /api/me/token` | Save or replace the user's Claude token. Body: `{"token": "..."}` |
| `DELETE /api/me/token` | Remove the user's token |
| `GET /api/me/notifications` | The user's notifications (section 15.3): the 50 newest, newest first; with `?after=<id>` the newer ones, oldest first. Items: `id`, `at`, `kind`, `text`, `task` (`id`, `title`, `repo`, `url`), `webhook` (`state`, `error`) |
| `PUT /api/me/webhook` | Save or replace the user's webhook. Body `{"url": "https://..."}`. 422 `invalid_webhook`. Returns `/api/me`, whose `webhook_host` names the host; the URL is never returned |
| `DELETE /api/me/webhook` | Remove the user's webhook |
| `PUT /api/me/jira` | Link the Jira account for Jira intake. Body `{"account": "..."}`: an account ID, a Jira profile URL (`…/people/<id>`) or an email; `""` unlinks. 422 `invalid_jira_account`, 409 `account_taken` (another user linked it, or logs in with that email). Admins can clear a wrong link on the Admin page |
| `PUT /api/me/automation` | Body `{"auto_revise": true\|false, "auto_fix_ci": true\|false}` (either may be left out): let reviewers' change requests and `/taskpod revise` comments, or failing checks, revise the user's done tasks (section 9) |
| `GET`, `POST /api/me/tokens`, `DELETE /api/me/tokens/{id}` | The user's API tokens (section 14); `POST` returns `token` once, only from a browser session |
| `GET /api/repos` | The repositories tasks can be submitted for (the task form's list) |
| `PUT /api/me/github` | Link the GitHub account for issue intake (section 15.4). Body `{"login": "octocat"}`; `""` unlinks. 422 `invalid_github_login`, 409 `login_taken`. The task JSON has `source` (`kind`, `ref`, `url`) for tasks from an issue, else `null` |
| `POST /api/me/webhook/test` | Send a test body (`event: "test"`, `task: null`) to the saved webhook now. 422 `webhook_failed` with the reason |
| `POST /api/tasks` | Create a task. Body below |
| `GET /api/tasks` | List own tasks (admins: all, with `?all=1`), newest first: the newest 200 and every older one that is not over yet (unfinished, open PR, or failed with saved work). `status` and `id_prefix` (the first characters of the id) choose among all tasks. With `limit` (at most 200) and `offset` it returns that page and the `total` |
| `GET /api/tasks/{id}` | Task detail |
| `GET /api/tasks/{id}/events` | Server-sent events stream of log lines; the first `status` event follows all lines stored so far. Ends without an `end` event when the session or token stops being valid (checked every 5 seconds) or the server shuts down |
| `POST /api/tasks/{id}/start` | Queue a `waiting` task (submitter only), also one that waits for another task |
| `POST /api/tasks/{id}/start-after` | Make a `waiting` or `queued` task wait for another task (submitter only). Body: `{"task_id": "...", "when": "done"\|"merged"}`; `task_id: null` stops waiting (the task stays `waiting`). 422 `invalid_dependency` or `dependency_cycle` |
| `POST /api/tasks/{id}/rerun` | Queue a `failed` or `cancelled` task without a PR again (submitter only): next attempt, earlier answers kept. With partial work (`partial_branch` in the task JSON) it continues on the same work branch; otherwise, or with `?fresh=1`, it starts from scratch on a new work branch `…-r<attempt>` |
| `POST /api/tasks/{id}/revise` | Revise a finished task from its open PR's review (submitter only). Optional body `{"instructions": "..."}`. 409 `not_revisable`, `pr_merged`, `pr_closed`; 422 `nothing_to_revise` without new feedback or instructions (section 9) |
| `POST /api/tasks/{id}/merge` | Merge the task's open PR once it is mergeable and its checks passed (admins only, section 9 "Merge"). Optional body `{"head_sha": "<the PR head you reviewed>"}`: 409 `head_moved` (with the current `head_sha`) when the head is another commit. 409 `merge_requested`, `not_mergeable`, `pr_closed`, `pr_branch_changed`. The task JSON carries `merge_state` (`requested`, `fixing`, `fixed`, `merged`, `failed`), `merge_detail` and `merged_at` |
| `DELETE /api/tasks/{id}/merge` | Withdraw a merge request that waits for checks (admins only) |
| `GET /api/releases` | Admins: per repository in `git.repoReleases`, what a release would do now (`sha`, `pending`, `commits`, `latest_tag`, `suggested_tag`, `problem`, `releasable`), and the latest releases (`history`) |
| `POST /api/releases` | Admins: release a repository. Body `{"repo": "...", "sha": "<head of the source branch as shown>", "tag": "v1.2.3"}` (`tag` only for type `tag`). 409 `source_moved`, `not_releasable`, `nothing_to_release`, `tag_exists`; 404 `no_release_config`; 502 `release_unknown` when GitHub did not confirm it |
| `POST /api/tasks/{id}/cancel` | Cancel a `waiting`, `queued`, `starting`, `running` or `needs_input` task |
| `POST /api/tasks/{id}/dismiss` | Dismiss a `failed` task (section 9, "Dismiss"); `POST /api/tasks/{id}/restore` undoes it |
| `POST /api/tasks/{id}/answer` | Answer the questions of a `needs_input` task. Body: `{"answers": [{"id": "...", "choice": "<option label>", "note": "..."}]}`, one item per entry of the task's `question_items` (section 10.5), or plain text `{"answers": "..."}`. Requeues the task |
| `POST /api/tasks/batch` | The same task for several repositories (section 9, "Batch"). Returns `{"batch_id", "tasks"}`. 403 `repo_not_allowed`, 422 for more than 20 |
| `GET /api/dashboard` | Team figures, `?days=7\|30\|90` (section 15, "Dashboard") |
| `GET`, `POST /api/templates`, `DELETE /api/templates/{id}` | Task templates (section 15.0) |
| `GET /api/repos/{owner}/{name}/branches` | Branch names of an allowed repository, for the base branch field: `{"repo", "branches", "available"}`. Read through the GitHub App, cached for 60 seconds; `available: false` and no branches when the Git host cannot be reached |
| `GET /api/admin/preflight` | Latest preflight report (admin) |

`POST /api/tasks` body:

```json
{
  "repo": "owner/name",
  "title": "Fix date format in invoice PDF",
  "prompt": "Full ticket text or instructions",
  "ticket_key": "SHOP-142",
  "base_branch": "main",
  "hold": false,
  "start_after": null,
  "start_when": "done"
}
```

`hold` creates the task as `waiting`. `start_after` (a task id) creates it as `waiting` for that task until it is `done` (`start_when: "done"`, its PR is opened) or its PR is merged (`"merged"`). The task must be the user's own and on the same repository, otherwise 422 `invalid_dependency`. `POST /api/scopes/{id}/task` takes `hold`, `start_after` and `start_when` too.

Rules for `POST /api/tasks`:

- 403 if the user has not accepted the usage notice.
- 409 with code `no_token` if the user has no token saved.
- 403 with code `repo_not_allowed` if `repo` does not match `TASKPOD_ALLOWED_REPOS`.
- 422 with code `unknown_branch` if the Git host says `base_branch` does not exist in the repository. The error adds `branch` and `suggestion`: an existing branch whose name differs only in case (`Dev` → `dev`), else `null`; the message then ends with "Did you mean `dev`?". If the Git host cannot be reached, the task is accepted (a warning is logged; the clone would still fail with `clone_failed`). `POST /api/scopes` and `POST /api/scopes/{id}/task` check the same way.
- The task's user is always the session user. There is no field to submit on behalf of someone else.
- Returns 201 with the task; status is `queued` (`waiting` with `hold` or `start_after`). The response also holds `overlaps`: the user's other unfinished (`waiting` to `needs_input`) tasks on the same repository and base branch, as `{id, title, status, base_branch}`. They are a warning only.

`PUT /api/me/token` never returns or logs the token. The token cannot be read back through any endpoint.

---

## 9. Task lifecycle

```
queued -> starting -> running -> pushing -> done
   ^         |           |          |
   |         |           +--> needs_input   (user answers -> back to queued)
   +---------------------------- answer
   |                     |
   |                     +--> waiting       (plan limit: back to queued at resume_at)
   +---------------------------- resume_at passed, or Start now
   |         |           |          |
   +---------+-----------+----------+--> failed
   +---------+-----------+-------------> cancelled   (also from needs_input)
```

| Status | Meaning |
| --- | --- |
| `waiting` | Saved for later (`hold`), waiting for another task (`depends_pending` set), or paused by the plan limit (`resume_at` set). Uses no slot; the submitter's Start now moves it to `queued`. The loop also queues it once the other task is finished, or at `resume_at` |
| `queued` | Accepted, waiting for a free slot for this user |
| `starting` | Job and per-task Secret created, pod not yet running |
| `running` | Runner is working |
| `pushing` | Runner finished; orchestrator opens the PR |
| `needs_input` | The pipeline had questions it could not settle alone. Pod is gone; the task waits for the user's answers, then returns to `queued` |
| `done` | PR exists, `pr_url` set |
| `failed` | See `failure_reason` |
| `cancelled` | Cancelled by the user or an admin |

`failure_reason` codes: `no_token`, `token_rejected`, `plan_limit`, `clone_failed`, `no_changes`, `timeout`, `disk_limit`, `max_turns`, `push_failed`, `pr_failed`, `pod_error`, `pipeline_not_installed`, `merge_conflicts`, `internal`.

A reconcile loop (`worker.py`) runs every 5 seconds and on Job watch events:

0. Release `waiting` tasks with `depends_pending` set whose `depends_on` task is `done` (for `merged`: and its PR is merged, asked from the Git host at most every 60 seconds) to `queued`, and clear `depends_pending`. A dependency that `stopped` (and is not dismissed) leaves the task `waiting`, and the task page says so: it is usually continued. One that failed otherwise, was cancelled or was dismissed cancels the task, unless it already has a pull request that is not closed: then only a later attempt (a revision, CI fix or merge fix) ended that way, and the task goes on waiting for the pull request. A cancelled task keeps `depends_pending`, so Run again makes it wait again when the other task is running, stopped or done by then, and otherwise queues it without waiting. Then move `waiting` tasks whose `resume_at` has passed to `queued`, as their next attempt; one that was also set to start after another task waits for both. Other `waiting` tasks are not touched by this step.
1. For each user without a task paused by the plan limit (a `waiting` task with `resume_at` in the future), promote `queued` tasks to `starting` while both limits hold: the user's active tasks in total stay at or below `TASKPOD_MAX_PARALLEL_PER_USER`, and the user's active `wavework` tasks stay at or below `TASKPOD_WAVEWORK_MAX_PARALLEL_PER_USER`. Select rows with `SELECT ... FOR UPDATE SKIP LOCKED` so a later move to several replicas is safe.
2. For `starting`: create the per-task Secret and the Job (section 10).
3. For `starting` and `running`: read Job and Pod state; stream new pod log lines to `task_events`.
4. When the pod terminates, read its termination message (section 10.3) and move to `pushing`, `needs_input`, `waiting` (plan limit, see below) or `failed`. For `needs_input`, read the questions from the pod log (section 10.5) before deleting the Job.
5. For `pushing`: open the PR through the Git host API, store `pr_url`, move to `done`.
6. On every terminal state and on `needs_input`: delete the Job (propagation `Foreground`) and the per-task Secret, in the same tick but only after the new state is committed, because the pod holds the only copy of the result. The loop does this by deleting every Job and Secret that no `starting` or `running` task (or running chat turn) owns. Do not rely on `ttlSecondsAfterFinished` for this.

Rules that belong to the lifecycle:

- Plan limit: a run that ends with `plan_limit` does not fail. The task becomes `waiting` with `resume_at` set to the reset time the runner reported (`resets_at`, section 10.3) plus one minute, or, without one, to now plus `TASKPOD_PLAN_LIMIT_RETRY_SECONDS`. `plan_limit_resumes` counts these pauses; once it reaches `TASKPOD_PLAN_LIMIT_MAX_RESUMES`, the next `plan_limit` fails the task with `plan_limit` as before. At `resume_at` the loop queues the task again on the same work branch as its next attempt, continuing on the partial work the stopped run pushed there (see Partial work below); Start now does the same earlier, and the task can be cancelled while it waits. The limit belongs to the user's plan, so while a task of a user is paused, the loop starts none of that user's other `queued` tasks; they start after the reset, or once the paused task is started or cancelled. The task page and list show "Paused: plan limit, resumes at HH:MM UTC", and `task_events` records the pause and the resume. A `waiting` task without `resume_at` (Save for later) is never queued by the loop and holds nothing back.
- Time limit: a run that ends with `timeout` and saved partial work does not fail the first time. The loop queues the task again at once as its next attempt (trigger `timeout_resume`) on the same work branch, at most `TASKPOD_TIMEOUT_MAX_RESUMES` times since a person last started the task; after that, or when the run saved nothing new, it fails with `timeout`. Revisions save no partial work, so they fail as before.
- Answering a `needs_input` task increments `tasks.attempt` and returns it to `queued`. Its previous Job and Secret are already deleted at that point (step 6).
- A `needs_input` task that waits longer than `TASKPOD_NEEDS_INPUT_DAYS` is set to `cancelled` by the cleanup CronJob.
- A `needs_input` task has no pod and does not count towards `TASKPOD_MAX_PARALLEL_PER_USER`. Active means `starting`, `running` or `pushing`.
- Every round of questions and answers is appended to `task_events` (stages `questions` and `answers`). `tasks.questions` and `tasks.answers` hold the latest round only. On requeue, all earlier rounds are added to the prompt.
- Git token refresh: GitHub App installation tokens expire after one hour and cannot be extended. While a task is `starting` or `running`, the loop mints a new token every 45 minutes and updates the per-task Secret (section 10.2). Once the sandbox's pod is gone, the loop revokes the tokens it got (best effort; after an orchestrator restart they expire by themselves). The orchestrator's own tokens are never given to a sandbox; it reuses them for up to 45 minutes.
- **Revise.** The submitter of a task with a PR that is `done` (or whose last revision `failed` or was `cancelled`) can ask for a revision from the task page or `POST /api/tasks/{id}/revise`, with optional extra instructions. The orchestrator then reads the PR through the GitHub App: it refuses when the PR is merged or closed, or no longer has `work_branch` as its head. It collects the review summaries, review comments (marked as outdated when their line is no longer in the diff) and conversation comments written after `revised_at`, only from authors with write access and without Taskpod's own comments. Write access means GitHub reports `write` or `admin` for the author on that repository (`GET /repos/{repo}/collaborators/{login}/permission`, needs *Metadata: read*, cached for 10 minutes; `maintain` reads as `write`); when GitHub does not say, an `author_association` of `OWNER`, `MEMBER` or `COLLABORATOR` counts instead. A review comment counts from the time its review was submitted, not from when its draft was written, and comments of a review still pending are left out. When the PR's head is not the commit the task pushed last, a task event says so. Without new feedback and without instructions it refuses. The revision request (feedback and instructions) is stored as a `revision` event; the task becomes the next attempt, `queued`, with `continue_branch` = `work_branch` and `revised_at` = now, and keeps `pr_url`. Its prompt is the task prompt with its clarifications, followed by the latest revision request. The runner continues the PR branch (section 10.3) and pushes new commits to it, which updates the PR. In `pushing`, a task that has a `pr_url` gets one PR comment with the run's summary instead of a new PR (section 10.4). A revision that ends with `no_changes`, whoever started it, leaves its PR as it was: the task becomes `done` again, the comment says that there are no new commits, and the PR stays watched. There is no trigger from GitHub: the cluster may not be reachable by webhooks.
- **Batch.** One submission for several repositories (task form *Also run in other repositories*, or `POST /api/tasks/batch` `{"repos": [...], "title", "prompt", "ticket_key", "base_branch", "hold"}`): at most 20 repositories, duplicates dropped, every one checked against `git.allowedRepos` before any task is created; all tasks are created in one transaction or none. Each repository gets `base_branch` if the Git host says it exists there, else its default branch (no base branch given: the default branch; Git host unreachable: as given). The tasks share `tasks.batch_id` and are otherwise ordinary tasks (own work branch, PR, queue slot); the task page lists the others of its batch. "Start after" is refused for a batch.
- **Automatic revisions.** A user can let reviewers revise their tasks (My token, `PUT /api/me/automation` `{"auto_revise": true}`; `users.auto_revise_since` = the time they turned it on, NULL = off). The intake loop then polls, every `TASKPOD_INTAKE_POLL_SECONDS`, the PRs of that user's `done` tasks that finished in the last 14 days, have no open merge, and whose PR was last seen open (`tasks.pr_state`; once merged or closed it is recorded and never polled again). It reads the feedback written after `max(revised_at, auto_revise_since)` from authors with write access. A review with state `changes_requested`, or any comment starting with `/taskpod revise` (case-insensitive), starts a revision exactly as the Revise button does, as the submitter, on their token, with a task event naming who asked. At most 3 per task (`tasks.auto_revisions`); after that only the button. The comment is quoted in the revision request under its author's name (up to 20,000 characters); only what the submitter types into the Revise form appears as the submitter's instructions. A revision the button would refuse (no token, PR changed) does not start: a task event says why and a PR comment says that it did not start, once per reason, and it is tried again every 10 minutes. To save API calls, a poll reads only the PR itself; reviews, comments and settled checks are read when the PR's `updated_at` or head changed, and every 10 minutes. When GitHub limits the rate, this polling and issue intake pause for as long as GitHub says (1 to 60 minutes). Only the token's owner can turn this on, so a reviewer never spends a seat without its owner's consent.
- **Fixing failing checks.** With its own opt-in (`{"auto_fix_ci": true}`, `users.auto_fix_ci_since`), the same poll looks at the checks of the PR's head of each `done` task that finished after the opt-in: when the head is still the task's own `commit_sha` (anyone else's push stops it), no check or status is pending, and some failed, it starts one revision with a section built from the failures, quoted and marked as output of the checks rather than instructions: per failed check run its name, conclusion and link, its output (title, summary, text; 6,000 characters), up to 30 annotations (`path:line: level: message`), and for GitHub Actions jobs the last 150 lines of the job log (`GET /repos/{repo}/actions/jobs/{id}/logs`, which redirects to a signed URL fetched without the token; needs the App's *Actions: read*, skipped without it; at most 100 MB or 60 seconds of a log are read), plus failed commit statuses with their description. The agent is told to fix the cause and never to disable or weaken checks. Cancelled and stale check runs are not failures. One fix per head (`tasks.ci_fixed_sha`), at most 2 per task (`tasks.ci_fixes`). Apps created from the admin page get *Actions: read*.
- **Merge.** An admin can ask Taskpod to merge the open PR of a finished task (task page or `POST /api/tasks/{id}/merge`); `merge_state` becomes `requested`. The request carries the head commit the admin decided on (`head_sha`; the task page sends the commit the task pushed last) and is refused with `head_moved` when the PR's head is another one; the page then shows the new head, links the comparison, and offers to merge at that commit. An API request without `head_sha` takes the head as it is. Every 30 seconds the loop reads the PR and the check runs and commit statuses of its head through the GitHub App (without the Checks and Commit statuses permissions it relies on GitHub's mergeable state: `clean` merges, `unstable` waits). It waits while GitHub has not computed mergeability or checks are pending; it stops (`failed`, with `merge_detail`) when checks failed, when a check was cancelled, no other run of it replaced it and GitHub does not report the PR as `clean`, the PR is a draft, closed, has another head branch, or GitHub reports it `blocked` (required reviews or rules), and after `git.mergeWaitSeconds` (default 6 h). When the PR is `clean` it merges with a merge commit, pinned to the head SHA it checked, sets `merged`, and deletes the work branch. When the PR has conflicts with its base (`dirty`) or is `behind` a base that must be up to date, the task gets one more attempt (`merge_state` `fixing`, trigger `merge_fix`): on the PR branch, always with the plain pipeline and `TASKPOD_MERGE_BASE=1`, the runner merges the base branch into it (section 10.3). The branch is merged, not rebased, because Taskpod never force-pushes. The attempt runs on the submitter's Claude seat like every attempt of the task, and comments on the PR like a revision. When it is `done`, `merge_state` becomes `fixed`: the loop waits two minutes for GitHub to register the new checks, reads the PR's new head from GitHub (never from the pod's result), then proceeds as above but never starts a second fix. It goes on without another request only when the new head is one merge commit whose parents are the approved head and a base commit, and whose tree equals that of GitHub's own test merge of those two commits (the PR's `merge_commit_sha`, noted when the fix is queued and again when its Job is created: `merge_test_base`, `merge_test_tree`). In every other case, so whenever conflicts were resolved, the merge stops (`failed`) with the new head in `merge_review_sha`; the task page links the comparison with the approved head and offers to merge at the new one. A failed fix attempt stops the merge. Revise is refused while a merge is under way. Merged elsewhere counts as `merged`.
- **Merge App.** Optional second GitHub App (`git.mergeApp`, or created on the admin page with `contents: write`, `pull_requests: read`, `metadata: read` and optionally `workflows: write`). Where it is installed it merges PRs, fast-forwards release branches, creates releases and deletes work branches; its tokens never reach a sandbox. The rulesets offered for such a repository name it, instead of the main App, as bypass actor, and close tag creation. Where it is not installed, the main App does these calls. When GitHub refuses the merge App (not: when the answer is lost), the call is tried once with the main App, for repositories that still have the earlier rulesets; both cases are shown (task log, Releases page). The preflight check `merge_app` lists per repository whether the App is installed and, from `current_user_can_bypass` of each ruleset, whether the main App still bypasses or the merge App does not.
- **Required rulesets.** With `git.requireRulesets` the loop reads the repository's rules before it mints the sandbox token; when branches outside `claude/**`, the default branch or tags are not restricted, the task fails with `internal` and the list. A complete answer is reused for 5 minutes. A Git host outage waits like any other (below).
- **Releases.** `git.repoReleases` names, per repository, how it is released: `promote` fast-forwards a release branch (`to`) to the head of a source branch (`from`), e.g. `prd` to `dev`; `tag` creates a tag and a GitHub release with generated notes on the head of `branch` (default `main`). The repository's own workflows run on the push to the release branch or the new tag. Admins see on the Releases page (and `GET /api/releases`) the commits not yet released and the commit a release would use (for `tag` the next patch version is suggested), and release with one button. The request carries that commit's SHA; a release is refused when the source branch moved since (`source_moved`), when a `promote` target has commits the source lacks (no fast-forward possible), or when the tag exists. When GitHub's answer to a release is lost (timeout, 5xx), Taskpod looks at the tag or the release branch: if the release is there it is recorded, otherwise the request fails with `release_unknown` and the history keeps a row without a link. Each release is stored in `releases` (repository, kind, branch or tag, SHA, previous SHA, number of commits, URL, admin, time).
- Git host outage: when the Git host does not answer, fails (5xx) or limits the rate while a task gets its Git token, its pull request or its revision comment, or while the loop looks for work that a lost sandbox pushed, the task stays in its status and the loop tries again with growing pauses (10 s up to 5 min) for up to 30 minutes; `task_events` records the first error. Any other error, or the end of that time, fails the task. After `pr_failed` the finished work is on the work branch: "Run again" (shown as "Open pull request") puts the task back to `pushing` in the same attempt, without a new run; `?fresh=1` starts over.
- Lost sandbox: when the Job of a task is gone, or it failed and left no result, the task fails with `pod_error`, after the loop asked the Git host for a pushed work branch (see Partial work). A Job that was created once is never created again for the same attempt, also when the task was still `starting`.
- Kubernetes errors: when Kubernetes refuses the Secret or Job for good (HTTP 400, 403, 413 or 422, e.g. an admission policy), the task fails with `internal` and the API's message. After any other error, and while a quota is used up, the task stays `starting` and the loop tries again with growing pauses (10 s up to 5 min); `task_events` records the first error. A chat turn gives up after 30 minutes. A pod log that cannot be read does not stop the other steps; the result of a pod that ended is held back for it for at most 5 minutes.
- `git.allowedRepos` is checked again before a sandbox gets its Git token: a task whose repository was removed meanwhile fails with `internal`.
- Sandbox output (log lines, termination message, questions, chat replies) is untrusted: NUL characters and lone surrogates are removed, a field of the wrong type counts as missing, and log lines are cut at 100,000 characters.
- Early sandbox death: some nodes kill a fresh sandbox container right after it starts (seen: exit 143 within milliseconds on k3s with gVisor). A pod that ends before the agent started (the runner printed no step after `clone`), within 60 seconds of its start, with no result and exit code 128, 137 or 143, or with the runner's SIGTERM result, or whose container could not start at all (`ContainerCannotRun`, `StartError`, `RunContainerError`, `CreateContainerError`), is not a failure of the task. The loop deletes its Job and Secret and starts a new pod for the same attempt after a backoff (10 s, then 30 s), at most 2 times; the Job name gets a suffix `-r<n>`, `tasks.attempt` stays, and `task_events` records "sandbox restarted: <why>". There is nothing to save then: the runner keeps partial work only once the agent started. After the second restart the next early death fails the task as before (`pod_error`). Scoping chat turns restart the same way (section 15.1).
- Partial work: when a run fails after the agent started (`plan_limit`, `max_turns`, `timeout`, a killed pod, …), the runner pushes the unfinished work to the work branch without a PR (section 10.3) and the loop sets `continue_branch` = `work_branch` (only that branch is accepted). If the pod ended without a readable result or is gone, the loop asks the Git host whether the work branch exists. Tasks with a PR (revisions) save no partial work. The task JSON shows `partial_branch`, and the task page links the branch and its comparison with the base. The next attempt starts from that branch: the plan limit resume does so by itself; "Run again" does by default, and "Start fresh" (`?fresh=1`) runs on a new branch and clears `continue_branch`. The prompt of such an attempt gets a section telling the agent that earlier partial work is on the branch and to continue from it. If such an attempt (no PR) ends with `no_changes`, the runner only means it added no commits on top of the branch: the loop asks the Git host to compare the work branch with `base_branch`, and when the branch is ahead it records the branch head as `commit_sha` and goes on as for `ok` (`pushing`, then a PR for the earlier attempts' commits) instead of failing the task. If the comparison fails or the branch has nothing new, the task fails with `no_changes` as before.
- **Draft pull requests.** A run that ends with `stopped` and `implemented` (section 10.3) has all of its work on the work branch and only its final checks open: tests that fail or cannot run in the sandbox, or a review finding. The loop does not fail it but goes to `pushing` with `tasks.gate_failed` set and opens the PR as a draft whose body starts with a warning and gives the agent's reason. Where GitHub has no drafts (private repositories on the free plan) it opens a normal PR titled `[Checks not passed] …`. The task is `done`; the inbox, the task page and the notification say that the checks did not pass. Taskpod does not merge a draft: a person marks it ready first. The attempt's end reason stays `stopped`. A revision that finishes clears `gate_failed`.
- **Dismiss.** The submitter (or an admin) can dismiss a `failed` task they won't go on with: `tasks.dismissed_at` is set, `status` stays `failed` (so statistics do not change), and `display_status` becomes `dismissed`: grey, out of the inbox, listed under *Cancelled or dismissed*. "Restore" undoes it, and a new attempt clears it. A `failed` task whose pull request is merged (a later revision or merge fix failed, or someone merged it by hand) needs no dismissing: the PR watch also reads the PRs of failed and cancelled tasks, and `display_status` is then `done`.
- Work branches are unique per task (see `tasks.work_branch`), so a resubmitted ticket never collides with an earlier attempt. The cleanup CronJob deletes remote work branches of `cancelled` and dismissed tasks that have no PR `TASKPOD_BRANCH_RETENTION_DAYS` after they were cancelled or dismissed, and those of other `failed` tasks that long after they failed, but only when the branch has no commits its base branch lacks. A failed task's branch with such commits is kept until the task is dismissed (also when the comparison fails), and is looked at again after a day (after an hour when the Git host gave an error); the cleanup then sets `continue_branch`, so the task offers *Continue* and stays in the inbox. It only ever deletes branches recorded in `tasks`.

The loop must be idempotent and safe to restart: all state lives in Postgres and Kubernetes, none in memory. Only one orchestrator replica runs the loop (use a Kubernetes Lease for leader election, or set replicas to 1 in v1 and document it).

---

## 10. Sandbox

### 10.1 Runner image

Base: `ubuntu:24.04`. Contents:

- `git`, `ca-certificates`, `curl`, `jq`, `ripgrep`, build basics, `tzdata`.
- PostgreSQL 16 with PostGIS, which the entrypoint starts as a throwaway test database on 127.0.0.1:5432 with test settings (no fsync, small WAL, a temporary file limit). It exports `TASKPOD_POSTGRES_URL`, `TASKPOD_POSTGRES_JDBC_URL`, and `DATABASE_URL` and `PG*` unless they are already set, and the agent's instructions name it and say there is no Docker. Optional for custom images.
- Claude Code CLI, installed with the official native installer. Pin the version with a build argument and record it as an image label.
- A non-root user `runner` (uid 10001) with home `/home/runner` and a writable `/work`.
- `entrypoint.sh`.

Teams may replace the image with their own (to add language toolchains), for all tasks or per repository (`sandbox.repoImages`, `TASKPOD_SANDBOX_REPO_IMAGES` = `{"owner/name": "image"}`; it replaces the pipeline's image for every task of that repository, so a wavework repository's image must be built on the wavework runner; scoping chats keep the default image). The contract is: the image provides `git`, `claude` and `/entrypoint.sh` behaving as below.

Toolchain images, published with every release from `runner/images/<name>/Dockerfile` on top of `taskpod-runner:<version>`, same user (uid 10001) and entrypoint: `taskpod-runner-node` (Node.js 26 LTS, npm, corepack with pnpm and yarn), `taskpod-runner-python` (Python 3.12 with venv and pip, uv), `taskpod-runner-jvm` (OpenJDK 21, Maven), `taskpod-runner-go` (Go 1.27). Each needs its package registry in `egress.extraHosts` (`runner/images/README.md`).

### 10.2 Job specification

One Job per attempt in `taskpod-sandbox`, name `taskpod-task-<short id>-<attempt>`, so a requeued task never collides with its earlier Job and runs stay distinct in logs.

- `backoffLimit: 0`, `activeDeadlineSeconds`: `TASKPOD_START_TIMEOUT_SECONDS` plus the timeout of the task's pipeline (`TASKPOD_TASK_TIMEOUT_SECONDS` for `plain`, `TASKPOD_WAVEWORK_TIMEOUT_SECONDS` for `wavework`), `ttlSecondsAfterFinished: 86400` (a finished Job keeps its result through an outage of the orchestrator; normally the loop deletes it within seconds). The time limit counts from the start of the runner container: once the loop sees it run, it patches `activeDeadlineSeconds` to the time the pod waited plus the timeout (the timeout is kept in the Job annotation `taskpod/time-limit-seconds`; a Job without it keeps its deadline). A pod that has not started after 2 minutes gets a line with the reason in the task's log; one that has not started within `TASKPOD_START_TIMEOUT_SECONDS` fails the task with `pod_error` and that reason.
- `restartPolicy: Never`, `automountServiceAccountToken: false`.
- `runtimeClassName`: per section 12.
- Security context: `runAsNonRoot: true`, `runAsUser: 10001`, `allowPrivilegeEscalation: false`, drop all capabilities, `seccompProfile: RuntimeDefault`.
- Resources: requests 500m CPU / 1Gi memory, limits 2 CPU / 4Gi memory, ephemeral storage limit 10Gi. All configurable in chart values.
- `/work` is an `emptyDir` with `sizeLimit` = the ephemeral-storage limit. The runner gets that limit as `TASKPOD_DISK_LIMIT_BYTES`; while an agent runs it measures the sandbox's disk use every 60 s (`TASKPOD_DISK_CHECK_SECONDS`) and at 85% (`TASKPOD_DISK_STOP_PERCENT`) stops the agent, saves partial work and ends with `disk_limit`, because an eviction leaves no time to save.
- The sandbox Git token (and the merge and release tokens) also carries `workflows: write` when the App's installation has that permission, so a change to `.github/workflows` can be pushed; a push GitHub rejects for it fails with `push_failed` and a summary that names the permission.
- Labels: `taskpod/task-id`, `taskpod/user-id`.

Environment, from a per-task Secret with the same name as the Job that has an `ownerReference` to the Job:

| Variable | Value |
| --- | --- |
| `CLAUDE_CODE_OAUTH_TOKEN` | The submitting user's token, decrypted by the orchestrator |
| `HTTPS_PROXY`, `HTTP_PROXY` | `TASKPOD_EGRESS_PROXY_URL` |
| `NO_PROXY` | `localhost,127.0.0.1,::1` |

Plain environment (not secret): `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` and `DISABLE_AUTOUPDATER=1` (verify both names against the current Claude Code settings reference), `TASKPOD_PIPELINE`, `TASKPOD_REPO`, `TASKPOD_GIT_HOST`, `TASKPOD_BASE_BRANCH`, `TASKPOD_WORK_BRANCH`, `TASKPOD_CONTINUE_BRANCH` (only when `tasks.continue_branch` is set), `TASKPOD_MAX_TURNS`, `TASKPOD_TITLE`, `TASKPOD_GIT_AUTHOR_NAME`, `TASKPOD_GIT_AUTHOR_EMAIL`, `TASKPOD_TIME_LIMIT_SECONDS` (the timeout; the runner counts it from its own start), `TASKPOD_DEADLINE` (Job creation plus the timeout as a Unix time, for runner images that do not know the former), `TASKPOD_SAVE_PARTIAL=0` for a task with a PR (a revision), and `TASKPOD_MERGE_BASE=1` with `TASKPOD_PIPELINE=plain` for a merge fix attempt (section 9).

`terminationGracePeriodSeconds: 20`: enough for the runner to push partial work on SIGTERM (section 10.3), short enough that a cancelled task's pod is gone within 30 seconds.

Extra plain environment from chart values `sandbox.env` (all repositories) and `sandbox.repoEnv` (`"owner/name": {...}`, wins over `env`), after the variables above, plus `TASKPOD_EXTRA_ENV` with their names. Names starting with `TASKPOD_`, `ANTHROPIC_` or `CLAUDE_CODE_`, the proxy variables, `DISABLE_AUTOUPDATER`, `ENABLE_CLAUDEAI_MCP_SERVERS`, `HOME` and `PATH` are rejected at install and at orchestrator start.

The prompt is mounted as a file at `/task/prompt.md` from the same Secret, and screenshots of a scoping chat as `/task/attachments/<n>.<ext>` (section 15.2).

The Git token is not an environment variable. It is a GitHub App installation token for this one repository (`contents: write` only), stored under key `git-token` in the per-task Secret and mounted as the file `/secrets/git/token` through a normal volume mount, without `subPath`, so the kubelet picks up updates. The git credential helper reads that file on every git call. The orchestrator replaces the token every 45 minutes (section 9), so a push late in a long task still works.

Hard rules:

- `ANTHROPIC_API_KEY` must never be set in the pod in `subscription` mode. If it is present, Claude Code uses it instead of the subscription token.
- The `--bare` flag must not be used. Bare mode does not read `CLAUDE_CODE_OAUTH_TOKEN`.

### 10.3 Entrypoint contract

`entrypoint.sh` does, in order:

1. Configure git identity and a credential helper that reads `/secrets/git/token` on every call (do not put the token into the clone URL or the git config).
2. `git clone` the repo into `/work/repo`, check out `TASKPOD_BASE_BRANCH`, create `TASKPOD_WORK_BRANCH`. With `TASKPOD_CONTINUE_BRANCH` set, clone that branch instead and create `TASKPOD_WORK_BRANCH` from it, so the new commits go on top of the earlier work and the push is a fast-forward. `no_changes` then means no commits on top of it.
   With `TASKPOD_MERGE_BASE=1` (a merge fix, section 9 "Merge"; plain pipeline only), fetch `TASKPOD_BASE_BRANCH` and `git merge --no-ff --no-edit origin/<base>` (step `merge`). Without conflicts, skip step 3. With conflicts, step 3 runs with the prompt that asks to resolve them; afterwards no conflicted file may still hold conflict markers or be unreadable, the merge is concluded with `git commit --no-edit` if the agent did not, and the base branch must be an ancestor of `HEAD`. Otherwise exit with `merge_conflicts` and push nothing.
2b. Per-repository setup (plain and wavework, not scoping chats, not a merge fix that merged cleanly): if the repository has `TASKPOD_SETUP_SCRIPT` (default `.taskpod/setup.sh`), run it with `bash` in `/work/repo`, stdin closed, at most `TASKPOD_SETUP_TIMEOUT_SECONDS` (Helm `sandbox.setupTimeoutSeconds`, default 900), as step `setup`, its output in the log and `/work/setup.log`. A failure or timeout does not fail the task: the agent's instructions say that it failed, with the exit code and the last 15 lines. It may leave background processes running. Untracked files it created are added to `.git/info/exclude` one by one, so they are not committed but files the agent adds beside them are; directories of dependencies, caches or build output (`node_modules`, `.venv`, `target`, ...) and directories with more than 500 files are excluded as a whole and named to the agent. Tracked files it changed are named to the agent (not the conflicted files of a merge fix). In wavework it runs in the main clone; the wave worktrees share only what it installs outside the repository.
3. Run Claude Code headless in `/work/repo` with the prompt from `/task/prompt.md`, streaming JSON output, with `TASKPOD_MAX_TURNS` and without interactive permission prompts.
4. If there are no changes, exit with result `no_changes`. If the session failed (any result other than `ok`), save the partial work instead (below) and exit with that result.
5. Commit all changes with message `<TASKPOD_TITLE>` and a trailer `Task: <task id>`, then push `TASKPOD_WORK_BRANCH`. The work exists only in the pod until then, so a failed push is retried with pauses growing from 5 seconds to a minute for up to `TASKPOD_PUSH_RETRY_SECONDS` (default 1200), never past `TASKPOD_DEADLINE` minus 30 seconds; a ref GitHub rejects (`[remote rejected]`, `! [rejected]`) is not retried. When the branch moved during the run (`! [rejected]`, e.g. a reviewer pushed to the pull request), the runner merges the new commits and pushes again, at most twice; a merge fix does not, because its commit is merged without another approval. If the push still fails, the result is `push_failed` and the work is saved on `<TASKPOD_WORK_BRANCH>-saved-<commit>`, which the summary names. If GitHub refused only changes to `.github/workflows`, the rest is pushed to the work branch as partial work (for a revision: to the `-saved-` branch) and the refused changes are printed to the log. Git repositories inside the working tree are committed as plain files when they were made during the run; clones of other repositories and worktrees are left out with a warning.
6. Write a JSON result to `/dev/termination-log` and exit.

Reference invocation for step 3. Verify every flag against the current Claude Code CLI reference before relying on it:

```bash
claude -p "$(cat /task/prompt.md)" \
  --output-format stream-json --verbose \
  --max-turns "$TASKPOD_MAX_TURNS" \
  --dangerously-skip-permissions
```

The prompt given to Claude is wrapped by the entrypoint with fixed instructions: work only inside the repository, do not push, do not open pull requests, run the project's tests if they exist, and finish with a short summary of the change. Pushing is done by the entrypoint, not by the agent.

Termination message format:

```json
{"result": "ok", "commit": "<sha>", "summary": "<last assistant message, max 2000 chars>"}
```

A `plan_limit` result adds `"resets_at": <unix seconds>` when Claude Code's output says when the limit resets (`resetsAt` of the rejected `rate_limit_event`); without it the orchestrator uses its retry delay (section 9).

Once a Claude Code session ran, the message adds `usage`, the figures of all sessions of the attempt (wavework: text-to-task and next-task; sub-agents are part of their session): `{"sessions", "turns", "peak_turns", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cost_usd", "models", "claude_ms"}`, plus `"partial": true` when they are estimated. They come from each session's final `result` event (`num_turns`, `duration_ms`, `total_cost_usd`, and `modelUsage` per model). A session without one (time limit, SIGTERM) is estimated from its assistant messages, each message id once, without a cost. `models` holds at most 4 ids, so the object stays at a few hundred bytes; the summary is shortened to fit the 4096-byte limit as before.

`result` is one of `ok`, `no_changes`, `needs_input`, `pipeline_not_installed`, `clone_failed`, `token_rejected`, `plan_limit`, `max_turns`, `timeout`, `disk_limit`, `push_failed`, `merge_conflicts`, `stopped`, `error`. `stopped` (wavework, and factories in `local-origin` mode) means the agent ended its session on purpose before finishing, for example a review must-fix left after the last review round, or ended it with work it never pushed to the local origin; the task fails with `failure_reason` `stopped`, and the UI shows it as a yellow "Stopped, work saved" instead of a red failure, since the next step is usually Continue. The agent is told to end such a run with a line `TASKPOD_NEEDS <decision|environment|fix>: <what the submitter has to decide or do>`; the runner moves it to the start of the summary, and the loop stores it in plain words as `failure_detail`, which the inbox and the task page show. Without the line `failure_detail` is the summary. When every task of the epic (at any depth) is committed on the work branch, by this attempt or an earlier one, the result also carries `"implemented": true`: the runner has closed those beads (not the epic) and pushed the beads, and the loop opens a draft pull request (section 9, "Draft pull requests"). A revision never reports it. A failed run that pushed partial work adds `"partial_branch": "<TASKPOD_WORK_BRANCH>"` and sets `commit` to the pushed commit. The entrypoint maps Claude Code's exit state and final JSON event to these codes. The mapping for `token_rejected` and `plan_limit` depends on the CLI's actual error output and must be confirmed with a real run during M1.

Additional entrypoint rules:

- Assert at start that the process is not root; exit with `error` otherwise. Custom team images must not break this silently.
- Write the stream-JSON output to a file and derive the result code from the final result event (its subtype and error text) with `jq`, not from the exit code. Capture a real sample of each failure during M1 and keep the samples as test fixtures.
- The termination message is limited to 4096 bytes by Kubernetes. Truncate the summary by bytes, not characters.
- Partial work. Once the agent has started, every failure keeps its work: commit the whole working tree as `WIP (taskpod): <TASKPOD_TITLE>` (body: the reason, "No pull request was opened", the `Task:` trailer; commit hooks skipped) and push it to `TASKPOD_WORK_BRANCH`, never to any other branch and never with force. No PR is opened. Write the result before the push, so it survives a kill during the push. Skipped when `TASKPOD_SAVE_PARTIAL=0`.
- Time limit. Stop the agent `TASKPOD_SAVE_RESERVE_SECONDS` (default 120) before the time limit ends (`TASKPOD_TIME_LIMIT_SECONDS` after the runner's start, which replaces `TASKPOD_DEADLINE`; without it `TASKPOD_DEADLINE` counts), save the partial work and exit with `timeout`, so the work is saved before the Job deadline kills the pod.
- SIGTERM (deadline, cancel, node drain): stop the agent, save the partial work with one push attempt of at most 10 seconds, write the result (`timeout` near the deadline, otherwise `error`) and exit within the termination grace period. Long steps run in the background with `wait`, so the handler starts at once. Once the finished work is pushed, `ok` is written before anything else happens (the bead push, `factory_after_push`), and a SIGTERM no longer changes it.
- Network limits. A Git call that hears nothing from the remote for `TASKPOD_GIT_STALL_SECONDS` (default 300) is given up and counts as a failed try; one that still moves may take `TASKPOD_GIT_TIMEOUT_SECONDS` (default 3600), never past `TASKPOD_DEADLINE` minus 30 seconds. One try of the bead push takes at most 5 minutes.
- Git LFS and submodules are not supported: LFS files stay pointers and submodule directories stay empty. The runner logs a warning and tells the agent when a repository uses them. An image with `git-lfs` configured (`filter.lfs.clean`) gets no LFS warning.

### 10.4 Pull request

The orchestrator, not the pod, opens the PR with its own GitHub App token (`pull_requests: write`). Sandboxes never receive a token with that right:

- Title: task title, prefixed with the ticket key when present.
- Body: the runner's summary, the submitting user's name, the task id, and a line stating that the change was produced by an automated Claude Code session and needs human review.
- Base: `base_branch`. Head: `work_branch`.

A revision (section 9) opens no PR: its commits are pushed to the PR's branch already. The same holds for a merge fix attempt (section 9, "Merge"); its comment says that the base branch was merged in. The orchestrator adds one conversation comment to the PR with the attempt number, the submitting user's name, the new head commit, the runner's summary and the same automated-session line. The comment starts with a hidden marker naming the task and attempt, so a restart does not post it twice and it is never read back as review feedback. If the comment fails, the task fails with `pr_failed`; the commits stay on the PR.

### 10.5 Pipelines

A pipeline is how the work is done inside the sandbox. Everything outside the sandbox (auth, vault, Job, egress, PR) is the same for all pipelines. The pipeline is chosen per repo through the chart value `git.repoPipelines`, passed to the orchestrator as `TASKPOD_REPO_PIPELINES`, falling back to `TASKPOD_PIPELINE_DEFAULT`. It is stored on the task. There is no UI or database setting for it in v1.

Contract every pipeline must meet:

- Input: the cloned repo on `TASKPOD_WORK_BRANCH` (with `TASKPOD_CONTINUE_BRANCH`, starting from that branch), the prompt file, the environment from 10.2.
- Output: commits on `TASKPOD_WORK_BRANCH` pushed to the remote, and the termination message from 10.3.
- It must never push to `TASKPOD_BASE_BRANCH` and never open or merge a pull request.

#### `plain`

Sections 10.1 to 10.3 as written: one `claude -p` call, the entrypoint commits and pushes.

#### `wavework`

Runs the team's existing wavework pipeline (https://github.com/csSTK/wavework) inside the sandbox, so tasks are planned into waves, implemented by sub-agents in worktrees, reviewed and checked red-before-green exactly as developers do locally.

Runner image `runner-wavework` = the base runner image plus Node.js 22+ and `bd` (beads). `gh` is left out on purpose: `/watch-ci` is not used, and the agent should have as few ways to reach GitHub as possible.

Preconditions, checked by the entrypoint before any model call: the repo contains `.claude/wavework.json` and is set up for beads. Otherwise exit with `pipeline_not_installed`. Taskpod never runs `wavework init` on a repo.

Steps:

1. Run the `text-to-task` skill headless with the prompt to create an epic with child beads. The wrapper instructs it not to wait for answers: if the request is too vague, it must output its clarifying questions and stop. The entrypoint then prints one marker line to stdout, `TASKPOD_QUESTIONS <json array>`, and exits with result `needs_input`. Each element is one decision: `{"id": "short-slug", "question": "...", "context": "...", "options": [{"label": "...", "detail": "...", "recommended": true}]}`, with 2 to 4 options and at most one recommended; an empty `options` list means a free-text answer. Plain strings (older runner images) are accepted as free-text questions. The task page shows the options one question at a time, with a "Something else" own answer for every question, and stores one answer per question id. On requeue, each round is added to the prompt as "question → chosen option (+ note)". The termination message carries only the result code, because questions can exceed its 4096-byte limit. The orchestrator reads the marker line from the pod log and stores the questions.
2. Run the `next-task` skill for the created epic. The wrapper tells `text-to-task` to create one epic whose children are all tasks, and not to ask how to structure it. Because `next-task` runs only an epic's direct children and stops on an open blocker outside the epic, the runner first works out the units of the run from beads, without changing any bead: the open beads outside the epic that its beads depend on (directly or through each other) run first in one `next-task-beads` session; then every open sub-epic at any depth gets its own `next-task` session, each after the sub-epics its beads depend on and before its parent; then the epic itself, or, when it has only sub-epics, the runner closes it with `bd close`. Each unit builds on the earlier ones through the local origin. An open epic outside, or a dependency loop, fails with `error` before any session. When beads cannot list an epic's children (3 tries), the run fails with `error` and keeps its work, rather than taking the epic for finished. A unit that ends without closing its beads stops the run with `stopped`, keeping the work already pushed. That includes the epic's own session: when it ends without a push and the epic is still open, the pushed sub-epics and blockers alone never count as `ok`. With more than one session the summary has one section per unit.
3. If the run produced no commits, exit with `no_changes`, as `plain` does; when the epic is closed but its commits never reached the local origin, exit with `stopped` and keep them as partial work. Otherwise verify that all new commits are on `TASKPOD_WORK_BRANCH` and pushed. Write the termination message with the last commit and the run summary.

Required changes in wavework (owner: wavework maintainers, tracked outside this repo):

| Need | Why | Until it exists |
| --- | --- | --- |
| Push target override, for example env `WAVEWORK_PUSH_BRANCH` | `/next-task` pushes to `baseBranch`; Taskpod needs the work branch | Entrypoint tries a local, uncommitted override of `baseBranch`. Must be proven in M1b with sub-agent worktrees. The Git token cannot write to a protected base branch, so a wrong push fails instead of landing |
| Non-interactive mode for `text-to-task` | No one can answer questions in a pod | Wrapper prompt as in step 1 |
| Dashboard off by env, or a machine-readable run log | The localhost dashboard is unreachable in a pod | Ignore the dashboard in v1 |

To verify first in M1b, before anything else is built on it: that wavework's skills run correctly under `claude -p` (headless), including sub-agents and git worktrees. Record the exact invocation in `DECISIONS.md`.

Rules specific to this pipeline:

- wavework runs several sub-agents plus reviewers per task and uses several times more of the user's plan than `plain`. `TASKPOD_WAVEWORK_MAX_PARALLEL_PER_USER` (default 1) is an additional limit inside the general one, not a separate allowance: with the defaults a user can run 2 `plain` tasks, or 1 `wavework` and 1 `plain`, never 3 tasks. `plan_limit` must be handled cleanly mid-run: the partial work is saved as in 10.3 (waves already pushed to the local origin, the working tree, and the commits and uncommitted work of an epic that wavework was still building in its own worktree), no PR is opened, and the task pauses until the limit resets (section 9); the resumed run continues on that work. Because wavework closes beads only once a whole epic is pushed and a stopped run pushes no beads, a continued run closes the beads that commits on its branch already name (wavework's `<title> (<bead-id>)`, on top of the real base branch, WIP commits excluded) before next-task starts, so they are not implemented twice.
- `TASKPOD_MAX_TURNS` applies to the top-level session only. Sub-agents are not limited by it. The timeout `TASKPOD_WAVEWORK_TIMEOUT_SECONDS` (default 3600) is therefore the only cost limit for this pipeline. This is an accepted risk for v1; raise the timeout only once there is real usage data.
- Beads created during the run are part of the branch and therefore of the PR.
- The `Task: <task id>` commit trailer is required only for `plain`. For `wavework`, the task id is in the PR body.
- `/watch-ci` is not used in v1. CI runs on the PR as for any other branch.
- The task page shows the pipeline name on each task, and for this pipeline the wave view of section 10.6: the waves, the beads in each wave with their sub-agents, and the overall progress.
- Progress lines. While `next-task` runs, the runner prints compact `TASKPOD_WAVEWORK <json>` lines into the pod log, derived from the top-level session's stream-JSON (`runner/waves.jq`): each sub-agent call (`agent`: call id, description, type, role `implement|review|other`, the child bead it names) and its result or task notification (`agent_end`: `done|blocked|failed|stopped`, or `running` for a background launch), SendMessage to an agent (`resume`), each child commit `git commit -m "<title> (<child-id>)"` (`commit`), `bd close` and `bd update --status blocked` (`bead_status`) and `git push` (`push`). Before and after the session it prints the epic (`epic`) and each child from `bd list --parent <epic> --all --json` (`bead`: id, title, status, blocking dependencies). Titles are cut to 160 characters; prompts and reports are not copied.

---

### 10.6 Steps on the task page

The task page shows each attempt as a list of steps with their own status, duration and log, like a CI run. Logs start collapsed; the running step, and the step a run stopped at, are open.

- The runner prints one line `TASKPOD_STEP <id> <title>` when a step starts. `plain`: `clone`, `claude`, `push`. `wavework`: `clone`, `beads`, `plan`, `implement`, `push`.
- The worker adds `TASKPOD_STEP pr Open pull request` (`Update pull request` for a revision) as an orchestrator event when the runner finished with `ok`.
- These lines are stored as ordinary events. The page groups the event stream itself: `starting attempt N` opens an attempt with a `setup` step, each marker opens a step, and every other line belongs to the step before it. A `questions` event ends the attempt at its current step. The task's status decides how the latest step ends.
- Steps not reached yet are listed from the pipeline's known steps, greyed out.
- `GET /tasks/{id}/log.txt` returns the whole log as plain text, for download and for browsers without JavaScript.

**Wave view (`wavework` only).** Above the steps, a panel shows the latest attempt that printed `TASKPOD_WAVEWORK` lines (section 10.5):

- A headline such as "Wave 2 of ~3 · 5/9 beads done" and a progress bar. The wave count is an estimate (`~`) while beads are not started: waves so far plus the longest chain of blocking dependencies among the beads not started yet.
- One group per wave, in order. wavework does not report waves in a pod, so they are inferred the way `next-task` runs them: an implementer for a child in no wave yet joins the current wave while any child of that wave is still open, and starts the next wave once all of them are committed, blocked or failed.
- Per bead: id, title, state (`Not started`, `Implementing`, `In review`, `Committed`, `Done` once closed in beads, `Blocked`, `Failed`, `Stopped`) and duration, and its sub-agents (implementer, reviewers) with their state and duration. Sub-agents without a bead (test gate, branch review) are listed separately, beads not started yet in a "Not started" group. The bead id and each sub-agent link to their line in the step log.
- When the run is over (or a new attempt started), anything still running shows as `Stopped`.
- The panel is derived from stored events, so it survives the pod. The SSE stream sends a `waves` event with the panel's HTML after the lines that changed it and on each status change; the page swaps it in and keeps the waves you opened or closed. The `TASKPOD_WAVEWORK` lines are hidden from the step log and kept in the raw log.

## 11. Token vault

- A user saves the token they created with `claude setup-token` through `PUT /api/me/token`.
- The orchestrator encrypts it with AES-256-GCM using `TASKPOD_MASTER_KEY` and a random 96-bit nonce, with the user id as associated data.
- Stored as Secret `taskpod-user-<user id>` in `taskpod-system`, key `token` = base64(nonce || ciphertext || tag).
- Decryption happens only when a Job is created. The plaintext exists in orchestrator memory for that call and in the per-task Secret in `taskpod-sandbox`.
- The per-task Secret is deleted with the Job. The cleanup CronJob deletes any per-task Secret older than the larger of the two pipeline timeouts + 15 minutes, and never one whose task is still `starting` or `running`.
- Deleting the user token deletes the Secret and sets `has_token = false`.
- The task page shows a warning from 30 days before `token_expires_at`.

RBAC: only the orchestrator service account can read Secrets in `taskpod-system`. No human role is created by the chart with that right.

Known and accepted limitation: the agent inside the sandbox can read its own environment and mounted secrets, so it can see the user's Claude token and the Git token for the duration of the task. This is bounded by (a) the egress allowlist, (b) the Git token's limits: one repository, `contents: write` only, refreshed only while the task runs and revoked once the pod is gone (or, after an orchestrator restart, expiring within one hour), and a repository ruleset that lets the App write only to `claude/**` branches, (c) the pod's lifetime. For the `plain` pipeline, a stronger variant is allowed if it fits M1: clone and agent run as two init containers in that order, and the main container pushes. This ordering matters: init containers run one after another, while ordinary containers all start together, so a push container cannot otherwise wait for the agent. Only the clone init container and the main container mount the Git token. The agent's log and result are then read from its init container. Record the choice in `DECISIONS.md`. The `wavework` pipeline pushes from inside the agent container, so it needs the token there. Document this in the README.

---

## 12. Isolation auto-detect

At startup and every 10 minutes the orchestrator lists `RuntimeClass` objects.

- `TASKPOD_RUNTIME_CLASS=auto`: prefer a RuntimeClass whose handler contains `kata`, then one whose handler is `gvisor` or `runsc`. If none exists, use no RuntimeClass.
- A specific name: use it; fail task creation with `internal` if it does not exist.
- `none`: never set one.

The selected mode is stored per task in `tasks.isolation` and shown on the task page. When the mode is `plain`, the task page shows a permanent banner: "Sandboxes on this cluster share the node kernel. Install gVisor or Kata Containers for stronger isolation."

The chart does not try to install a node runtime. That requires node-level access and differs per provider.

---

## 13. Network

Standard Kubernetes NetworkPolicy filters by IP and port, not by host name. A host allowlist therefore needs a proxy.

- `taskpod-sandbox` gets a default-deny policy for ingress and egress.
- One allow rule: egress from sandbox pods to the egress proxy pods in `taskpod-system` on the proxy port. No DNS: the orchestrator resolves the proxy and injects it as `hostAliases` (DNS lookups would be an exfiltration channel).
- The egress proxy is a forward proxy (for example Squid or tinyproxy) that permits `CONNECT` only to hosts in `egress.allowedHosts`.
- Default `egress.allowedHosts`: `api.anthropic.com`, `cdn.playwright.dev` and `playwright.download.prss.microsoft.com` (browser downloads), the configured Git host and its API host. Confirm the complete list of hosts Claude Code needs in subscription mode against its network documentation during M3, and add them.
- Teams can add hosts (package registries) in chart values.
- Maven and Gradle ignore `HTTPS_PROXY`; the entrypoint writes the proxy into `~/.m2/settings.xml` and `~/.gradle/gradle.properties` unless the image has them.

If the cluster's network plugin does not enforce NetworkPolicy, the proxy is still configured through `HTTPS_PROXY`, but a pod could bypass it. Preflight detects this and the task page shows a warning.

---

## 14. Authentication of users

- `oidc` mode: authorization code flow with PKCE. User record created on first login from `sub`, `email`, `name`. The first OIDC user becomes admin when there is no admin yet. After a switch from `local` there is one, so nobody is promoted; `taskpod set-admin <sub>` gives the role to an OIDC user. A failed login shows the login page with the reason.
- `local` mode: the chart creates one admin account with a generated password, printed in `NOTES.txt` as a command to read it from a Secret. Admins create further accounts in the UI, and can set a new password for one, which ends its sessions and deletes its API tokens. Users change their own password under My token with the current password, plus a code when two-factor authentication is on; their other sessions end and their API tokens are deleted, this session goes on. A local admin who sets another user's password or turns off their two-factor authentication types their own password; wrong ones are counted as at login. The `admin` password only comes from the Secret; when it changes, the restart that applies it does the same to `admin`.
- **Wrong passwords.** After 10 in a row, one more attempt per 30 seconds (429 `too_many_attempts`); the count is forgotten after 15 minutes. It is kept per user name, and separately for each browser the user logged in with before (signed cookie `taskpod_device`, 180 days), so guessing elsewhere does not lock the user out of their own browser. At most 2 password checks run and 8 wait (503 `busy`); known browsers have 8 more places. Limits per client address belong at the ingress, which knows the addresses (README has examples; the chart sets none). Failed logins are audited.
- **Disabled users.** An admin can disable any user but themselves on the Admin page: their sessions end, their API tokens are deleted, both logins refuse them, and none of their tasks, chats, intake issues or automatic revisions start (queued ones stay queued). A run under way goes on until it ends or is cancelled. A merge that would need a fix attempt on their Claude account fails instead. Enabling them again lets the queued tasks start; sessions and tokens do not come back.
- **After login** the user returns to the page they asked for (kept in the session; only paths on this site).
- Sessions: signed, `HttpOnly`, `Secure`, `SameSite=Lax` cookies; 12-hour lifetime. CSRF protection on all state-changing routes.
- Optional `auth.allowedEmailDomains` in chart values restricts who may log in.
- **Two-factor authentication** (`local` mode only; OIDC users get it from their identity provider): TOTP (RFC 6238: SHA-1, 6 digits, 30-second steps, one step of drift either way). A user turns it on under My token: Taskpod makes a 160-bit secret, shows it as a QR code (`otpauth://` URI, issuer `Taskpod`) and as text, and turns it on once the user types a valid code; this ends the user's other sessions (session epoch) and shows 10 one-time recovery codes once (only their SHA-256 is stored). The secret is stored encrypted with the master key (vault, purpose `totp`) in `users.mfa_secret`. After a right password, the session holds only the pending user (`mfa_uid`, 5 minutes) until a code or recovery code is typed on `/login/mfa`. Each code is accepted once (`users.mfa_last_step`). 5 wrong codes in a row refuse every code for 15 minutes (`mfa_failures`, `mfa_locked_until`, in the database so restarting the login does not reset them). `POST /auth/local/login` takes the code as `totp` (401 `mfa_required` / `bad_mfa_code`, 429 `mfa_locked`). Turning it off needs the password and a code; new recovery codes need a code. Admins can turn it off for another user on the Admin page (their own needs the password and a code, like everyone's); `taskpod reset-mfa <user>` does the same from the pod. API tokens are not asked for a code, and cannot change passwords or two-factor settings.
- **API tokens** for scripts and the CLI (`cli/`, command `taskpod`): a user creates them on My token or with `POST /api/me/tokens` `{"name", "days": 30|90|365}`, which returns the token (`tp_` + 32 random bytes, URL-safe base64) once; table `api_tokens` keeps its SHA-256, a 10-character prefix to recognise it, the name and `expires_at`. At most 20 per user; `DELETE /api/me/tokens/{id}` revokes one. A request with `Authorization: Bearer tp_...` is authenticated by that token alone (a wrong, expired or revoked token is a 401; a cookie on the same request is ignored) and needs no CSRF token, since a browser never sends that header by itself. A token can do everything its user can, except create tokens, manage users or set up the GitHub App (403 `session_required`): a leaked token cannot make a longer-lived one or an account. Logging out does not revoke tokens.

---

## 15. Task page

Server-rendered. Pages:

1. **Login.**
2. **Usage notice** (first login only): the text from section 2 and a confirm button.
3. **Inbox** (home, `/`): the user's tasks in four lanes by what they have to do next. **Needs you**: `needs_input` (button: answer the questions), `waiting` without `resume_at` or a dependency (saved for later; button: Start now), and `failed` tasks that ended in the last 7 days or still have saved work without a pull request (not dismissed, PR neither merged nor closed), each with its failure reason in plain words and the action that fixes it (Run again, Save a new token, or Open task; the reason code below it, not for `stopped`) and **Dismiss**, which says when saved work would be deleted. **Working**: queued, active, and waiting for a plan limit or another task. **Ready to review**: `done` with a pull request that is open (button: Review PR; link: Ask Claude to revise). **Done this week**: merged or closed pull requests and cancelled tasks of the last 7 days. Older tasks are only under **All tasks**; a task that still needs the user, runs, or has an open pull request is in the Inbox however old it is. For a failed task with a pull request the action is Revise instead of Run again. The page refreshes every 5 seconds, and stays as it is when nothing changed. Every page's header has an **Ask Claude to…** field that opens the task form with the text filled in; the menu is Inbox, All tasks, Team (the dashboard) and Settings (links to My token, Notifications, Templates, Scoping chats and, for admins, Admin and Releases). `/?status=<filter>` redirects to `/tasks?status=<filter>`.
4. **All tasks** (`/tasks`): the task list with filters (all, waiting, active, needs you, done, failed, cancelled or dismissed). The failed filter has checkboxes to dismiss several tasks at once; the page does not refresh while some are picked. 100 tasks per page.
5. **New task** (`/tasks/new`, `?prompt=` fills the text): form (repo dropdown from allowed repos, base branch with the repository's branches as suggestions, title, ticket key, prompt text area, "Start after" one of the user's tasks once its PR is opened or merged); an empty title is the first line of the prompt (at most 80 characters). The task list shows a task that waits for another as "waits for #<short id>". When the user has unfinished tasks on the chosen repository and base branch, the form warns and offers "Start after this" for each with one click. It does not block submitting. A base branch that does not exist is refused (section 8); with a suggestion the form offers it as one click ("Use `dev`"). The same holds for the Scope form and its **Create task**. Enter in a text field submits the form as **Submit task** does. The new-task and new-chat forms carry a one-time `form_key`: the same form sent twice creates one task (or batch, or chat), and the second request leads to it. A refused form comes back with everything that was typed; text sent after the session ended is kept in the browser tab and filled in again after the login.
6. **Task detail**: status, isolation mode, live log (SSE), summary, PR link, cancel button. For a `wavework` task, the wave view of section 10.6 (waves, beads, sub-agents, "wave 2 of ~3, 5/9 beads done"), updated live. A **Time and usage** card: totals (run time, queue wait, turns, tokens, API-equivalent cost) and one row per attempt (why it started, queue wait, run time, turns of `max_turns`, tokens, cost, why it ended; "unknown" when the pod ended without figures, `*` when estimated). The cost is labelled as Claude Code's API-equivalent estimate, not a bill. `GET /api/tasks/{id}` carries the same as `usage: {totals, attempts}`; `GET /api/tasks` carries `usage.totals`, and the task list shows run time and turns per task. The task it waits for (and whether that one failed), the tasks waiting for it, and for a `queued` or `waiting` task without a dependency the overlap warning with "Start after" buttons. While a merge is under way the page follows it. When the live log loses its connection, the page says so and reconnects. For the submitter of a finished task with a PR: **Revise from review**, with an optional text box for extra instructions (section 9). When the PR was closed unmerged, neither Revise nor Merge is offered; **Check again** reads the PR after it was reopened on GitHub. The prompt section shows the latest revision request. For a failed, cancelled or paused task with partial work: links to the work branch and its comparison with the base; for a failed or cancelled one "Continue" (default) and "Start fresh" instead of "Run again".
7. **My token**: save or replace token, expiry date, delete. Own password and two-factor authentication (section 14, local accounts). Short instructions: run `claude setup-token` on your own machine and paste the result.
8. **Admin**: users, all tasks, preflight report, the GitHub App (created here with GitHub's manifest flow when the Helm values name none: owner, name, optional Workflows permission; the key is stored encrypted with the master key; *Replace this App* forgets it so another can be created; until then tasks and scoping chats are refused with `no_github_app`), the repositories (from `git.allowedRepos`, wildcards expanded to the App's installed repositories: App installed, last ruleset result, pipeline, release, the `claude/**` rulesets as JSON to import on GitHub, the optional merge App with its setup steps, installed repositories outside `git.allowedRepos`, and a step-by-step guide to add one), and a summary of the runs (attempts that got a sandbox) of the last 30 days per pipeline: tasks, runs, median and p90 run time and turns, the share that hit `max_turns` and the time limit, the total API-equivalent cost, and tuning hints (a limit hit by at least 10% of the runs, or a limit that 90% of at least 10 runs stayed under by half).

There is no control to choose another user for a task.

### Getting started

Until every step is done, the Inbox starts with a checklist: the GitHub App exists (admins:
link to the Admin page's GitHub App section), at least one repository is available for tasks, the
user saved their Claude token, and the user submitted a task. Each open step links to where it is
done; non-admins see the first two as "An admin ...". `scripts/quickstart.sh` installs the
published chart into a local kind cluster for a trial (`--repos`, `--version`, `--calico`,
`--down`).

### Dashboard

Page **Team** (`/dashboard`, every user) and `GET /api/dashboard?days=7|30|90` (default 30): the tasks submitted in the period, by everyone. Totals: tasks (done, failed, cancelled, still active), pull requests (merged, closed unmerged, open), merge rate = merged / (merged + closed), median time from submission to the pull request (`tasks.pr_opened_at`, set when Taskpod opens it, also as a draft) and to the merge, and the sum of Claude Code's API-equivalent cost of all attempts. The same per repository, per week (tasks, PRs opened, merged, cost of attempts ended that week), where tasks came from (form or API, GitHub issues, Jira), batches, automatic revisions and CI fixes, and failure reasons. Per person only for admins (`users` is `null` otherwise). A failed task whose pull request is merged counts as done, as on its page. The weeks start with the one the period begins in. Medians are nearest-rank, as on the admin page.

To know about merges done on GitHub, the PR watcher reads, every 15 minutes per PR and at most 40 per poll, the PRs of `done` tasks of the last 60 days that are not known to be merged or closed, for every user, and records `pr_state` and `merged_at` (GitHub's merge time).

### 15.0 Templates

Saved task forms (`task_templates`: owner, name unique per owner, title, prompt, optional repository and base branch, `shared`). A user sees their own and the shared ones; only admins create shared templates, and only the owner (or an admin, for shared ones) deletes one. The task form offers a *Template* picker that fills its fields and *Save as template* (a template with the same name is replaced; at most 100 per user); page **Templates** lists and deletes them. API: `GET /api/templates`, `POST /api/templates` `{"name", "title", "prompt", "repo", "base_branch", "shared"}`, `DELETE /api/templates/{id}`.

### 15.1 Scoping chats

A user can talk the next task through with an agent before the task exists (page **Scope**). The agent reads the repository and keeps a task draft up to date: title, scope, out of scope, decisions, open questions and the full task text. **Create task** turns the draft (optionally edited) into a normal task and closes the chat. A chat can be closed at any time, also while the agent answers: its sandbox is then deleted and the answer dropped. It offers "Start after" and the overlap warning like the task form. The aim is a task text complete enough that the run does not stop with questions.

- **One Job per agent turn.** Sending a message queues a turn. The worker runs it like a task with pipeline `scope`: Job `taskpod-scope-<id>-<turn>`, the submitter's Claude token, the plain runner image, the same isolation, egress proxy and Pod Security settings, a time limit of `TASKPOD_SCOPE_TIMEOUT_SECONDS` (900) with the same time to start as a task and `--max-turns` = `TASKPOD_SCOPE_MAX_TURNS` (40). The Job and its Secret are deleted when the turn ends.
- **Read-only.** The Git token is an installation token with `contents: read` only. The runner clones the base branch, disables the edit tools (`Edit`, `Write`, `NotebookEdit`, `AskUserQuestion`) and never pushes.
- **Stateless sandbox.** Each turn's prompt holds the instructions, the whole conversation and the current draft. Of a conversation over 300,000 bytes it holds the first message and the newest ones, and says how many are left out. The agent ends its final message with one line `TASKPOD_SCOPE {"reply", "options", "draft"}`, which the runner prints and the worker reads from the pod log. Without a readable marker, the final message becomes the reply and the draft stays as it was. A draft holds up to 100,000 characters of task text (as a task's prompt does) and 12 entries per list; when more was sent, an `error` message in the chat names what was cut.
- **Limits.** One running turn per user (`scope_max_parallel_per_user`, 1); further turns wait as `queued`. A failed turn (timeout, rejected token, plan limit, clone failure, a sandbox the cluster refuses) becomes an error message in the chat; the user can send again.
- **Early sandbox death.** A turn whose pod dies before the agent started (section 9) is started again as a new Job with the same conversation and draft, after 10 s and then 30 s, at most 2 times per user message. Each restart adds a chat message with role `restart` ("Sandbox restarted: …"), which is not part of the agent's prompt.
- **Base branch.** Creating a chat checks the base branch like `POST /api/tasks` (section 8). **Create task** checks it again; for a chat whose branch does not exist it offers the suggested branch, which then becomes the chat's and the task's base branch.
- **Allowed repositories.** `git.allowedRepos` is checked for every message and again when its turn starts, not only when the chat is created.
- **Privacy.** A chat is visible only to its user, admins included.
- **Data.** Tables `scope_sessions` (repo, base branch, status `queued|running|idle|closed`, turn, job name, draft JSON, created task) and `scope_messages` (role `user|agent|error|restart`, text, options JSON, the agent's tool lines JSON).
- **API.** `GET/POST /api/scopes`, `GET /api/scopes/{id}`, `POST /api/scopes/{id}/messages` (`{"message"}`), `POST /api/scopes/{id}/task` (optional `{"title", "prompt", "base_branch"}`; `base_branch` replaces the chat's).

### 15.2 Screenshots in scoping chats

A user message of a scoping chat can carry screenshots, e.g. of a bug or a design. The agent of every later turn, and every run of the task created from the chat, can look at them. They never enter the repository and are deleted once the task is done.

- **Upload.** The chat forms (new chat and each message) take up to 4 images per message (`screenshots`, multipart), and images pasted into the message box. The page shrinks large images in the browser to a long edge of 1568 px (Claude scales larger images down anyway), as PNG, else JPEG, small enough that all of a message's images fit the chat's limit together. It decodes and previews them without `blob:` URLs, which the page's CSP does not allow. The API takes `"screenshots": [{"name", "data"}]` (base64) on `POST /api/scopes` and `POST /api/scopes/{id}/messages`.
- **Limits.** PNG, JPEG, GIF or WebP, recognized by their first bytes (the file name and the browser's type are ignored); at most 450 KB each, 8 and 600 KB per chat. Rejected uploads are a 422 `invalid_screenshot`; the page keeps the typed message.
- **In the sandbox.** The images are keys `attachment-<n>.<ext>` (`data`, base64) of the per-task Secret and are mounted with the prompt as `/task/attachments/<n>.<ext>`, numbered in chat order. A scoping turn's prompt names them under their message; a task's prompt gets a section "Screenshots" with each path, its name and its message, and tells the agent to look at them with the Read tool and not to copy them into the repository. A Secret holds at most 1 MiB: images that do not fit next to the prompt are left out, oldest first, and a task's prompt says how many.
- **Viewing.** `GET /scope/{id}/screenshots/{n}` and `GET /api/scopes/{id}/screenshots/{n}` return an image of the user's own chat, with its sniffed type, `nosniff`, `Content-Security-Policy: default-src 'none'; sandbox` and `Cache-Control: private, no-store`. The chat shows thumbnails; the task page tells its submitter how many screenshots go with the task.
- **Deletion.** The bytes are deleted (the row stays, so the chat can show "Screenshot deleted"): when the task created from the chat becomes `done`, i.e. its pull request was opened or updated, with a task event; when the chat is closed without a task; and by housekeeping, for `failed` and `cancelled` tasks after `TASKPOD_BRANCH_RETENTION_DAYS` (until then "Run again" still has them) and for chats without a task untouched for `TASKPOD_NEEDS_INPUT_DAYS`. A revision of a done task runs without them.
- **Data.** Table `scope_attachments` (chat, message, name, MIME type, size, bytes or NULL, deleted at).

### 15.3 Notifications

The submitter of a task hears when it needs them or is finished, without keeping its page open.

- **What.** One notification per new notable state of a task: `pr_opened`, `pr_updated` (done after a revision; when it made no new commits the kind stays and the text is "Revision finished, nothing to change"), `failed` (with the reason), `stopped` (soft failure), `needs_input`, `paused` (plan limit, with the resume time), `merged`, `merge_failed` (with the first line of `merge_detail`). Nothing while a merge is open: its fix attempt's end is not news, the merge's is. Cancelled tasks are not notified: the submitter cancelled them, or the housekeeping that cancels them follows a `needs_input` that was.
- **How.** Every tick, after the steps that change tasks, the worker compares each task's notable state with `tasks.notified_state` and adds a `notifications` row when it changed. The state key holds the attempt (and the resume time, the merge request time), so a rerun that ends the same way notifies again. A revision clears a failed merge (`merge_state`), so its own end is notified. Tasks finished more than 7 days ago (or whose merge was requested that long ago) are not compared. Tasks from before this feature have `notified_state` NULL and take their current state silently, so an upgrade sends nothing.
- **Browser.** The **Notifications** page turns on desktop notifications per browser (the Notification API; the choice is kept in `localStorage`). While any Taskpod page is open, it polls `GET /api/me/notifications?after=<newest seen>` every 20 s and shows each new one; clicking it opens the task. The first poll in a browser only records the newest id.
- **Webhook.** A user can save one URL. Each notification is POSTed as JSON: `event` (`task.<kind>`), `id`, `at`, `text` and `content` (one readable line with the task title, repository and the PR or task link, so Slack, Mattermost and Discord incoming webhooks show it as is), `task` (`id`, `title`, `repo`, `ticket_key`, `status`, `failure_reason`, `attempt`, `pr_url`, `url`). Links are absolute when `TASKPOD_PUBLIC_URL` is set. Webhooks are sent from a loop of their own, next to the reconcile loop, so a slow endpoint delays no task. A 2xx status within 5 s, connection included, is success (the DNS lookup before it has 5 s too); the answer's body is not read. Otherwise retries after 1, 5 and 30 minutes, then the row is `failed` with the reason, shown in the page's list. An attempt is counted before it is sent and leased for 2 minutes: one cut off by a restart is sent again after that, so a receiver can get the same `id` twice. Redirects are not followed.
- **URL rules.** The URL is often a secret (Slack and Discord put the credential in the path): it is encrypted like the token (vault, with the purpose in the associated data), shown only by its host, and never logged or put in an error. Unless `TASKPOD_NOTIFY_ALLOW_PRIVATE_HOSTS` (Helm `notifications.allowPrivateHosts`) is set, only `https` URLs whose host resolves to public addresses only are accepted, checked when saved and again before each send, and the request goes to the checked address (TLS still verifies the certificate for the URL's host), so a second DNS answer cannot redirect it to an internal service. No user info in the URL. An internationalized host name is stored and sent in its `xn--` form.
- **Retention.** Notifications older than `TASKPOD_EVENT_RETENTION_DAYS` (30 when that is 0) are deleted by housekeeping.
- **Data.** Table `notifications` (user, task, at, kind, text, webhook state, attempts, next try, error); `tasks.notified_state`; `users.notify_webhook`, `users.notify_webhook_host`.

### 15.4 Issue intake

An open GitHub issue becomes a task when someone adds the intake label (`TASKPOD_INTAKE_LABEL`, Helm `intake.github.label`, default `taskpod`; empty turns it off).

- **Polling.** The App has no webhook. A loop next to the reconcile loop lists, every `TASKPOD_INTAKE_POLL_SECONDS` (60), the open issues with the label in every allowed repository (pull requests excluded). An issue whose `updated_at` did not change since the last look is skipped; otherwise its latest `labeled` event of the label is read.
- **Whose task.** The person who added the label (the event's actor): labelling needs triage access, so that is who asked. The task belongs to the Taskpod user who linked that login on the **My token** page (`PUT /api/me/github`, unique, case-insensitive) and runs on their Claude token. There is no other mapping: the issue's author, assignees or commenters never choose the user.
- **Edited after the label.** The labeller vouches for the text they saw. Before a task starts, one GraphQL query reads the title and body together with who edited them (`userContentEdits`, `lastEditedAt`, `editor`, and the `RENAMED_TITLE_EVENT` timeline items). When anyone but the labeller, or someone GitHub does not name, edited either at or after the time of the label event, no task starts (`rejected`) and the comment asks to read the issue again and to label it again. The prompt uses the title and body of that query. If GitHub does not answer it, the event stays unhandled and the next poll tries again.
- **Once per label event.** Table `intake_items` records each handled event (`github:<event id>`, so a renamed repository starts nothing again; earlier versions wrote `owner/name#12@<event id>`, which still counts), written in the same transaction as the task. Removing the label and adding it again asks for a new task; a later edit or comment does not.
- **The task.** Title: the issue title. Prompt: title, body, the issue's reference and URL, the labeller, and up to 30 comments by people with write access (as for *Revise*, section 9), oldest first, cut at 60,000 characters. Base branch: the repository's default branch. Pipeline as for any task. `tasks.source` = `github_issue`, `source_ref` = `owner/name#12`, `source_url`; the task page links the issue. The PR body says `Closes #12`.
- **Feedback on the issue.** With *Issues: write*, Taskpod comments once per event (marked `<!-- taskpod-intake`): the task link, or why there is none: nobody linked the login (`unlinked`), the user has no token or did not accept the notice (`not_ready`), or the task was refused (`rejected`, e.g. a repository outside `git.allowedRepos`). With *Issues: read* only, tasks still start, without comments.
- **Admin page.** Section *Issue intake*: the last check, errors per repository (e.g. the App lacks *Issues*), and the last 10 handled events.
- **Permission.** Apps created from the admin page get *Issues: read and write*. An existing App needs it added on GitHub and accepted by each installation.

**Jira.** The same for Jira Cloud, when `intake.jira` (`TASKPOD_JIRA_URL`, `_EMAIL`, `_API_TOKEN`, `_LABEL` default `taskpod`, `_PROJECTS` = `{"SHOP": "acme/shop"}`) is complete. REST API v3, checked against Atlassian's OpenAPI document: `GET /rest/api/3/search/jql` with `project in (<mapped projects>) AND labels = "<label>" AND statusCategory != Done` (the endpoint requires a bounded query; `nextPageToken` pages), `GET /rest/api/3/issue/{key}/changelog` (`startAt` pages) for the latest history entry whose `labels` item adds the label, and `GET`/`POST /rest/api/3/issue/{key}/comment` with Atlassian Document Format bodies.
- The labeller is the history entry's author. An issue created with the label has no such entry: then its `creator`, which never changes, unlike the reporter. That needs a history without label changes, or one whose first label change found the label there already; with any other history no task starts. Labels are compared without case, as in JQL. The key in `intake_items` is `jira:<issue id>@<history id>` or `jira:<issue id>@created`, so an issue moved to another project starts nothing again; the keys of earlier versions (`<KEY>@…`) still count.
- Before a task starts, Taskpod reads the summary and description again (`GET /rest/api/3/issue/{key}`) and after that the whole changelog. When a `summary` or `description` entry at or after the label's entry (for an issue created with the label: any such entry) has another author than the labeller, or none, no task starts (`rejected`) and the comment asks to read the issue again and to label it again. If Jira does not answer, or not with the whole changelog, nothing is recorded and the next poll tries again.
- Users link their Jira account (`users.jira_account`) by account ID, profile URL or email. Jira returns `emailAddress` only when the user's privacy settings allow it, so the account ID is the reliable link. An email the labeller shows matches a linked email, or the login email of a user who linked nothing.
- The task: title = summary; prompt = summary, the description converted from ADF to Markdown-like text, the issue key and link, the labeller, and the last 30 comments by the labeller and by accounts linked to Taskpod users who are not disabled (matched like the labeller); the prompt says how many comments by other people were left out (of the newest 1,000); `ticket_key` = the issue key (so the branch and PR title carry it); base branch = the mapped repository's default branch. `source` = `jira_issue`, `source_ref` = the key; the PR body links the issue (`Jira: [SHOP-142](…)`), as merging a PR cannot close a Jira issue.
- Taskpod's Jira comments start with `[Taskpod]` (ADF has no hidden markers) and are left out of prompts. One comment per handled event; a crash between recording the event and commenting loses that comment, not the task.
- Errors (for example HTTP 401 for a wrong token) are listed on the admin page without the token.

---

## 16. Helm chart

Chart name `taskpod`. Key values:

```yaml
image:
  orchestrator: { repository: "", tag: "" }
  runner:       { repository: "", tag: "" }
  runnerWavework: { repository: "", tag: "" }

auth:
  mode: local            # local | oidc
  oidc: { issuer: "", clientId: "", clientSecretRef: "" }
  allowedEmailDomains: []

modelAuth: subscription  # subscription | api_key | bedrock | vertex
pipelineDefault: plain   # plain | wavework

git:
  provider: github
  host: github.com
  githubApp: { appId: "", privateKeySecretRef: "" }
  repoPipelines: {}      # "owner/name": wavework
  allowedRepos: []

sandbox:
  namespace: taskpod-sandbox
  runtimeClass: auto
  timeoutSeconds: 3600
  startTimeoutSeconds: 1800
  maxTurns: 80
  maxParallelPerUser: 2
  waveworkTimeoutSeconds: 3600
  waveworkMaxParallelPerUser: 1
  branchRetentionDays: 7
  eventRetentionDays: 30
  needsInputDays: 14
  resources: {}
  env: {}                # extra task pod env, all repositories
  repoEnv: {}            # "owner/name": {NAME: value}

egress:
  allowedHosts: [api.anthropic.com, platform.claude.com, cdn.playwright.dev, playwright.download.prss.microsoft.com]

postgres:
  bundled: true
  externalUrlSecretRef: ""
  storage: 20Gi
  appArmorProfile: ""

ingress:
  enabled: false
  host: ""
  className: ""
  tls: {}
```

Templates: namespaces, service accounts, Role and RoleBinding (orchestrator rights limited to `taskpod-sandbox` plus its own Secrets), orchestrator Deployment and Service, optional Ingress, Postgres StatefulSet, egress proxy Deployment, Service and ConfigMap, NetworkPolicies, generated Secrets (`TASKPOD_MASTER_KEY`, session secret, local admin password) that survive `helm upgrade` (use `lookup`), preflight hook Job, cleanup CronJob, `NOTES.txt` with the usage notice.

### Preflight

Runs as a `pre-install` and `pre-upgrade` hook and on demand from the admin page. Writes its report to a ConfigMap `taskpod-preflight`.

| Check | Fail or warn |
| --- | --- |
| Kubernetes version >= 1.27 | fail |
| Can create Jobs and Secrets in the sandbox namespace | fail |
| RuntimeClass for Kata or gVisor present | warn |
| NetworkPolicy enforced (a probe pod in the sandbox, in the tasks' RuntimeClass, verifies that a denied connection is blocked) | warn; `unknown` when the pod does not report |
| Default StorageClass present when `postgres.bundled` | fail |
| DNS resolves the Git host from inside the cluster | fail |
| Egress proxy reaches `api.anthropic.com:443` | fail |
| Ingress class exists when `ingress.enabled` | fail |

A failed check stops the install with a readable message naming the check and the fix.

---

## 17. Logging and observability

- Orchestrator logs structured JSON to stdout.
- Pod logs are streamed into `task_events` after redaction.
- `/metrics` in Prometheus format, without login inside the cluster (`http://taskpod.<namespace>:8080/metrics`). A request that comes through the Ingress or another proxy (it names the public host, or has `X-Forwarded-For`) needs a login or an API token, else 401. It serves tasks by status, task duration histogram, queue length, failures by reason. Per attempt (`task_attempts`): histograms `taskpod_attempt_duration_seconds` and `taskpod_attempt_turns` (labels `pipeline`, `end_reason`), counters `taskpod_attempt_api_equivalent_cost_usd` and `taskpod_attempt_tokens` (`kind`), all recorded when an attempt ends, and the gauge `taskpod_attempts_last_30d` (`pipeline`, `end_reason`) from Postgres at scrape time.
- Audit lines (who submitted what, token saved or deleted, admin actions) go to the same log with `audit=true`.

---

## 18. Milestones and acceptance tests

Implement in order. Do not start a milestone before the previous one passes.

### M1: one task in a pod

Scope: runner image, entrypoint, Job creation, reconcile loop, GitHub client, Postgres schema. No UI, no auth; a CLI command `taskpod submit` creates a task for a seeded user whose token is read from a manually created Secret.

Acceptance:

1. On a `kind` cluster, `taskpod submit --repo <test repo> --title "Add a line to README" --prompt "..."` ends with status `done` and a PR on the test repo containing the change.
2. After completion, no Job, Pod or per-task Secret for the task remains in `taskpod-sandbox`.
3. A prompt that changes nothing ends in `failed` with `no_changes` (a revision that changes nothing ends in `done`).
4. With `TASKPOD_TASK_TIMEOUT_SECONDS=30` and a long task, the task ends in `failed` with `timeout` and the pod is gone.
5. An invalid Claude token ends in `failed` with `token_rejected`.
6. Neither token appears in `task_events` or orchestrator logs (test greps for both).
7. Killing and restarting the orchestrator while a task is `running` still ends in the correct terminal state.
8. Token refresh: with the refresh interval set to 1 minute for the test, the file `/secrets/git/token` in a running pod changes, and a push made after the first token was revoked succeeds.
9. Submitting the same ticket twice produces two different work branches.

### M1b: wavework pipeline

Scope: `runner-wavework` image, pipeline selection, `needs_input` status and requeue, section 10.5.

Acceptance:

1. Headless check: on a test repo with wavework installed, the documented invocation runs `text-to-task` and `next-task` under `claude -p` to completion. If this fails, stop and report; do not build workarounds without the project owner.
2. A clear task on that repo ends in `done` with a PR whose commits were produced by wavework (beads and review artefacts present).
3. The base branch of the test repo has no new commits after the run. The PR is the only change.
4. A deliberately vague task ends in `needs_input` with the questions stored; after answers are supplied the task requeues and ends in `done`.
5. A repo without `.claude/wavework.json` on this pipeline fails with `pipeline_not_installed` before any model call.
6. The same test repo on pipeline `plain` still passes M1 test 1.
7. Questions longer than 4096 bytes arrive complete in `task_events`.
8. Two rounds of questions on one task are both kept and both reach the prompt of the third run. Each run has its own Job name, and answering within seconds of the questions appearing starts the next run without an `AlreadyExists` error.
9. With the default limits, a user with one active `wavework` task can start one `plain` task; a second `wavework` task and a third task of any kind stay `queued`.
10. With `TASKPOD_WAVEWORK_TIMEOUT_SECONDS` set higher than `TASKPOD_TASK_TIMEOUT_SECONDS`, a `wavework` task runs past the general timeout and its Secret is not removed by the cleanup job while it runs.

Verify and record in `DECISIONS.md` during M1b:

- Dependencies: whether the repo's wavework scripts need `node_modules`. If yes, the entrypoint runs `npm ci` and `registry.npmjs.org` must be in `egress.allowedHosts` for repos on this pipeline.
- Dashboard hook: that wavework's `SessionStart` hook neither slows down nor breaks `claude -p`. If it does, the entrypoint works around it until wavework can switch the dashboard off by env.
- Beads persistence: that beads created by `bd` end up in committed files before the "everything pushed" check. Add an explicit export or sync step if the installed beads version needs one.

### M2: task page and users

Scope: local auth, sessions, usage notice, token vault, all API endpoints in section 8, UI pages in section 15, per-user parallel limit, cancel.

Acceptance:

1. A new user must accept the usage notice before any other page works.
2. A user without a token gets 409 `no_token` on task creation and a clear message in the UI.
3. Saving a token creates an encrypted Secret; the stored value does not contain the token in clear text; no endpoint returns it.
4. User A cannot see or cancel user B's tasks. There is no way to submit a task as another user (API test with a forged `user_id` field).
5. A third task by one user stays `queued` while two are active, then starts.
6. Cancel on a running task ends in `cancelled` and removes the pod within 30 seconds.
7. The live log shows lines while the task runs.

### M3: Helm chart and cluster portability

Scope: chart, preflight, isolation auto-detect, egress proxy, NetworkPolicies, OIDC mode.

Acceptance:

1. `helm install` on a fresh `kind` cluster with only required values gives a working install; M1 test 1 passes through the UI.
2. Preflight fails the install with a readable message when `git.githubApp.appId` is set without its key Secret.
3. On a cluster with a gVisor RuntimeClass, tasks record `isolation = gvisor`; without one, `plain`, and the banner is shown.
4. From inside a sandbox pod, a request to a host not on the allowlist fails; a request to the Git host succeeds (on a cluster that enforces NetworkPolicy).
5. `helm upgrade` keeps `TASKPOD_MASTER_KEY`; tokens saved before the upgrade still work.
6. OIDC login works against a test provider (for example Dex or Keycloak in `kind`).
7. `helm uninstall` removes everything except the Postgres volume claim, and documents how to remove that.

### M4: hardening and completeness

Scope: limits, cleanup CronJob, metrics, audit lines, allowed repo patterns, token expiry warning, README, licence file, `NOTES.txt`.

Acceptance:

1. A task for a repo outside `allowedRepos` is rejected with `repo_not_allowed`.
2. A per-task Secret left behind (simulated crash) is removed by the cleanup job.
3. A user whose token expires within 30 days sees the warning.
4. The usage notice appears in README, `NOTES.txt` and at first login, with identical wording.
5. `/metrics` exposes the metrics in section 17.
6. Pod security: the sandbox pod passes the Kubernetes `restricted` Pod Security Standard.

### M5: install test on three clusters

Run the full end-to-end suite on: `kind`, one managed cloud cluster, one on-prem or self-managed cluster. Record for each: Kubernetes version, network plugin, isolation mode, preflight report, test results. Fix what fails; anything that cannot be fixed becomes a documented requirement.

### Later (not v1)

Jira webhook intake, `api_key` / `bedrock` / `vertex` model auth, GitLab provider, audit export.

---

## 19. Rules for the implementer

- Follow this spec. Where it is silent, choose the simplest option and note the choice in `DECISIONS.md`.
- Where this spec says "verify" or "confirm", check the current official documentation or test against the real tool, and record the result in `DECISIONS.md`. Do not guess CLI flags or host names.
- Every milestone ends with its acceptance tests automated under `tests/`.
- No secret value in logs, events, error messages or test output.
- No feature that lets one user act with another user's token.

---

## 20. Open items for the project owner

1. Confirm with Anthropic's current terms that running users' subscription tokens through this service is allowed for a team, and confirm the usage notice wording. Do this before M2, not before release. If the answer is no, `modelAuth: api_key` becomes the v1 default and must be implemented in M2.
2. Choose the licence.
3. Create a GitHub App installed only on the allowed repositories, with `contents: write` and `pull_requests: write`. Add a repository ruleset so the App can create and update only `claude/**` branches. Protecting the base branch alone is not enough, because `contents: write` would otherwise let the App change or delete other people's branches. Confirm the exact ruleset setup in GitHub's documentation.
4. Decide `auth.mode` and, for OIDC, register a client with your provider.
5. Provide a test repository and one real Claude token for the M1 tests.
6. Decide where images are published (registry) and who may pull them.
7. Decide which repositories use the `wavework` pipeline, and schedule the wavework changes listed in section 10.5.
