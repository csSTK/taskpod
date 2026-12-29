# Decisions

Choices made where BUILD_SPEC.md is silent, and results of the "verify" / "confirm" items.
Newest milestone first.

## Finished work is not lost

- **Retry state is in memory.** The pauses of a Git host outage are not stored: a restart tries at
  once and starts the 30 minutes again, which needs no migration and harms nothing.
- **A moved branch is merged, not rebased**, so the push stays a fast-forward. On a conflict no
  second agent run resolves it; the work goes to a `-saved-` branch for a person to merge. Taskpod
  does not track or delete these branches.
- **Nested Git repositories.** One without commits made `git add -A` stage nothing. A repository
  with a remote and commits counts as a clone of something else and is left out; any other one
  is the agent's work and is added as files.

## Factories other than wavework

The user wants other factories to work with Taskpod as seamlessly as wavework, installed as a
package, without making the wavework setup worse (docs/factories.md).

- **wavework is not moved onto the new interface.** Its code path (`wavework.sh`, its image, its
  settings, the wave view) stays as it was. The factory path sits next to it. A rewrite would risk
  the setup that works today for no gain to its users. The only shared change is in
  `save_partial`: a local origin may now come from a factory too (`LOCAL_ORIGIN`). For wavework
  that still evaluates exactly as before.
- **A manifest first, a script only when needed.** Most factories are slash commands run in
  order. A declarative `factory.json` covers them, and Taskpod keeps the parts that are hard to
  get right: partial work, questions, plan limit, disk guard and push retries. Scripts reuse the
  same helpers and hooks instead of a second contract.
- **Two git modes**, from the two shapes seen: factories that leave work in the clone, and
  factories that push their finished work (wavework's local bare origin, reused as is).
- **A package is a directory in the runner image** (`/usr/local/lib/taskpod/factories/<name>/`),
  or the manifest inline in the values. The image carries the factory's tooling anyway, and the
  values need no code. Scripts only come from an image, never from the values.
- **The runner gets `TASKPOD_PIPELINE=factory` and `TASKPOD_FACTORY=<name>`**, not the factory's
  name as the pipeline. A factory can then never take a built-in pipeline's code path. Names of
  built-in pipelines (and `scope`, `merge`, `factory`) are reserved.
- **Validated twice**: the chart and the orchestrator reject unknown pipelines and bad manifests
  at install or start time. The runner checks the manifest again, because it may come from an
  image.
- **Per-factory limits** follow the wavework ones: own timeout, and own running tasks per user on
  top of `sandbox.maxParallelPerUser`.
- **The example factory ships in `taskpod-runner`**, so the mechanism can be tried with one line
  of values.
- Not verified here: a real third-party factory end to end on a cluster. The runner tests use a
  fake `claude`.

## Trying it out

- **Quickstart on kind with the published chart**, not built images: a first try should take
  minutes and need no build toolchain. The GitHub App is created on the Admin page, so the script
  asks for nothing but the repository patterns. kindnet does not enforce NetworkPolicy, so the
  script says so and offers `--calico` (as the e2e setup does).
- **A checklist instead of a wizard**: the steps happen on different pages (and partly on
  GitHub), so the Tasks page only shows what is still missing and links there; it disappears for
  good once the first task is submitted.
- Not verified end to end here: the quickstart script was checked with shellcheck and its Helm
  values with `helm template`, but not run against a real kind cluster.

## API tokens and the CLI

- **Tokens instead of logging in from the terminal**: OIDC users have no password to give a
  CLI, and a copied session cookie would expire after 12 hours.
- **Only the hash is stored**, as for passwords; the token is high-entropy, so a plain SHA-256 is
  enough (no slow hash needed) and allows a lookup by hash.
- **Bearer requests skip CSRF**: CSRF exists because browsers attach cookies by themselves; they
  never attach an Authorization header. A bearer request ignores any cookie, so a page cannot
  mix the two.
- **Tokens cannot make tokens**, and they always expire (30, 90 or 365 days).
- **The CLI is a separate package** (`cli/`, only `httpx`), installed from the Git tag with
  `uv tool install`, not published to PyPI: one release process instead of two.

## Dashboard

- **Visible to everyone, per person only for admins.** Team figures help everyone decide what to
  hand to Taskpod; a ranking of colleagues is a manager's view.
- **Counted by submission date.** A task belongs to the period it was submitted in, whatever
  happened later, so a period's numbers settle instead of moving with every merge.
- **Merges on GitHub are polled for everyone**, not only for users with automation: otherwise
  the merge rate would count only Taskpod's own Merge button. One PR read per task per 15
  minutes, for 60 days, at most 40 per poll.
- **Tables, no charts**: no chart library in the page, and the numbers are few.

## Templates and batches

- **Templates are plain saved forms**, no placeholders: a template filled in by the form is easy
  to edit before submitting, and placeholders would need their own syntax and validation.
- **Personal by default, shared only by admins**, so one user cannot put text into everyone's
  picker.
- **A batch is just tasks with a shared id.** Each keeps its own branch, PR, queue slot and
  retries, so nothing in the worker changes; the per-user parallel limit spreads them out.
- **All or nothing**: a batch with one disallowed repository creates no task, so a resubmit does
  not duplicate the others.
- **Base branch per repository**: the given branch where it exists, else the default branch,
  because repositories of one team rarely share every branch name.

## Per-repository setup and toolchain images

- **`.taskpod/setup.sh` in the repository**, not in Helm values: the people who know how to
  install a project's dependencies own the repository, and the script versions with the code.
  It runs with the same rights as the agent, which could run it anyway.
- **A failing setup does not fail the task.** Often the agent can still do the work (or fix the
  setup); it is told what failed. A hard failure would cost a whole attempt for a flaky registry.
- **Its files stay out of the commit** through `.git/info/exclude`, so a project without a
  `.gitignore` entry for `node_modules` does not get it pushed. Tracked files it changes are
  only named to the agent: reverting them could undo something the setup needed.
- **Per-repository images replace the pipeline's image** for that repository, wavework included:
  one value per repository is simpler than one per repository and pipeline.
- **Four toolchain images** (node, python, jvm, go) built in the release workflow on top of the
  runner, so the first try of a team with a common stack needs no image of their own. Versions
  were the current ones on Docker Hub when added (Node 26 LTS, Go 1.27, uv 0.13.13); Renovate
  pins and updates the `FROM` digests. Node 25+ no longer bundles corepack, so it is installed
  from npm.

## Fixing failing checks

- **Separate opt-in** from automatic revisions: a red check is not a reviewer's request, and
  some teams have flaky checks they would rather rerun than "fix".
- **Only Taskpod's own head.** When someone else pushed to the PR, its checks are theirs to fix.
- **Only when nothing is pending**, so one fix sees every failure, and **once per head**: if the
  fix does not change the head (the run found nothing to change), the same failures do not start
  another. At most 2 per task.
- **What the agent sees:** check-run output and annotations (Checks: read, already granted) and,
  for GitHub Actions, the last 150 log lines, which is where test failures actually are. The log
  endpoint redirects to a signed blob URL; it is fetched with a separate client and no token, so
  the installation token never leaves for another host. *Actions: read* is optional: without it
  the log tail is skipped.
- **"Do not disable or weaken checks"** is in the instructions: the easiest way to green is to
  skip a test.

## Automatic revisions

- **Opt-in by the token owner.** A revision runs on the submitter's seat; a reviewer starting one
  without the submitter's consent would be "acting with another user's token" (spec 19). The
  setting is per user, and only feedback after the moment it was turned on counts, so turning it
  on does not revise every task with an old change request.
- **Triggers: Request changes, or `/taskpod revise`.** Both are explicit acts of a reviewer with
  write access; ordinary comments are not (a question is not a request to change code). The
  revision itself still reads all new feedback, like the button.
- **At most 3 per task**, against loops between a reviewer bot and the agent.
- **Polling in the intake loop** (no webhook), only for opted-in users' done tasks of the last 14
  days with an open PR; a merged or closed PR is recorded and never asked about again.

## Issue intake from GitHub

- **Polling.** The user's choice, to keep the App without a webhook (no public endpoint, nothing
  to verify). One list call per repository per minute; an issue's events are read only when its
  `updated_at` moved, so a labelled issue that waits costs nothing.
- **The labeller, not the author, picks the user.** Adding a label needs triage access, so it is
  the act of someone the repository trusts; an issue author can be anyone on a public repository.
  The labeller's Taskpod user runs the task on their own token (spec 19: no feature lets a user act
  with another user's token).
- **Linking is a claim, not a proof.** A user types their GitHub login; Taskpod does not verify it
  (that would need an OAuth flow). Claiming someone else's login only makes their labels spend the
  claimer's seat, on issues the repository already trusts; the login is unique, so a squatted
  login is visible to its owner (409) and an admin can clear it. Good enough for one team.
- **Once per label event, not per issue.** Removing and re-adding the label is the natural "try
  again"; editing the issue is not a request.
- **Comments only from people with write access**, as for revisions: the labeller vouches for the
  issue body, not for every comment on a public issue.
- **Default branch, not `main`.** Issues name no branch; the repository's default branch is what a
  developer would start from.
- **Jira** (0.2.2): v3 endpoints taken from Atlassian's OpenAPI document (`swagger-v3.v3.json`),
  since the reference pages render only in a browser. `search/jql` because `/search` is marked
  deprecated there. Users link an account ID rather than an email, because the document says
  `emailAddress` may be null by privacy settings. Per-project repository mapping in Helm values:
  Jira issues name no repository, and a component or label convention would be per-team policy.
  One service account (email + API token) reads and comments; users' own Jira credentials are
  never needed. No `Closes`: the PR links the issue; closing it stays with the team's workflow.

## Notifications

- **Channels: webhook and browser.** The user's choice. Slack, Discord and Mattermost are covered
  by the webhook's `text`/`content` line instead of their own integrations; no email (no SMTP
  settings to add).
- **Compare states, do not hook transitions.** Status changes happen in a dozen places (worker,
  service, housekeeping). The worker compares each task with `tasks.notified_state` once per tick
  instead, so a new transition cannot forget to notify. The comparison is limited to unfinished
  tasks and those finished in the last 7 days. NULL marks tasks from before the migration: they
  take their state silently, so an upgrade sends no burst.
- **Cancelled is not notified.** Usually the submitter did it. The housekeeping cancel after
  `needsInputDays` follows a `needs_input` notification.
- **Browser: polling, not Web Push.** Web Push needs VAPID keys, a service worker and a push
  service the orchestrator must reach; polling an endpoint every 20 s while a page is open needs
  none of that. Notifications arrive only while a Taskpod tab is open; the webhook covers the rest.
- **SSRF.** A webhook URL makes the orchestrator send a request wherever a user says, and the
  orchestrator can reach Postgres, the Kubernetes API and cloud metadata. By default only https
  to hosts whose every address is public; the request goes to the checked address with
  `sni_hostname` and the `Host` header set to the URL's host (verified against httpbin.org: the
  request succeeds, a wrong host name fails TLS verification). A new HTTP client per request, as
  a pool would key connections by address and could reuse one host's TLS connection for another.
  `notifications.allowPrivateHosts` lifts both rules for in-network targets.
- **No signature header.** The URL is the credential, as with Slack's own webhooks. A signing
  secret can be added later without changing the body.

## wavework: runs that finish without bead edits

Three runs on a test repository failed at `next-task`'s bead check after a full planning run: an epic whose
children were sub-epics (01f4a404), and epics whose tasks depended on open beads outside the epic
(71b5ddc4, bfc300c5). The user wants such runs to go through without anyone changing beads.

- **The planner keeps one epic level** (the user's choice), and is told not to ask how to
  structure the epic: 01f4a404 asked, and "one parent, five sub-epics" was the answer.
- **The runner orders the work, `next-task` stays as it is.** wavework's skills stop on these
  cases by design, and Taskpod does not patch them. `plan_run` reads the bead tree first: open
  blockers outside the epic run in one `next-task-beads` session (it orders them by their own
  dependencies), then each open sub-epic in its own `next-task` session, then the epic. One
  session per epic keeps each context as small as a local run; `next-task-batch` would put them
  all in one.
- **The runner closes a parent left with only sub-epics** with `bd close`, instead of a
  `next-task` session that would only do that.
- **Not handled:** a dependency on an open epic outside, and loops. Both fail before any session,
  with the beads named.
- Blockers from another epic land in this task's pull request. They are closed in beads when the
  run pushes, as every wavework run's beads are.

## Screenshots in scoping chats

- **Deleted when the task is done.** The user's choice: once the pull request is opened (or a
  revision updated it), nothing needs the screenshots. A revision of a done task therefore runs
  without them. `failed` and `cancelled` tasks keep them for "Run again", up to the branch
  retention; chats closed without a task delete them at once, abandoned ones after the
  needs-input period. Both reuse existing settings instead of a new one.
- **Postgres, not object storage.** At most 600 KB per chat, deleted soon after: a bytea column
  needs no new component. Deleting sets `data` to NULL and keeps the row, so the chat can show
  that a screenshot was there.
- **Delivered through the per-task Secret.** The sandbox has no network path to the
  orchestrator, and the prompt already comes from that Secret, which is deleted with the Job.
  The 1 MiB Secret limit sets the size limits: 600 KB raw is about 800 KB in base64, leaving room
  for the prompt; `attachments.fit` drops the oldest images when a long chat's prompt needs more.
- **Shrunk in the browser.** No image library on the server: the page scales screenshots to
  1568 px on the long edge (Claude's own limit before it scales down) and tries PNG, then JPEG.
  The server only checks the type by its first bytes and the size.
- **Only the submitter sees them**, like the chat itself; admins don't.

## Robust starts: early sandbox death and the base branch check

Scoping chat eeb0be32 failed because its sandbox container was killed with exit 143 milliseconds
after it started (k3s with gVisor on some nodes), and its base branch was `Dev` where the
repository has `dev`.

- **What counts as an early death** (`early_death.py`): the container could not start at all
  (terminated reason `ContainerCannotRun`, `StartError`, `RunContainerError`,
  `CreateContainerError`), or, while the agent had not started (no runner step after `clone` in
  the pod log) and the container ran at most 60 s (`ran_seconds`, from the container's
  `startedAt`/`finishedAt`; unknown counts as early): no termination message and exit code 128,
  137 or 143, or the runner's own SIGTERM result (`error` whose summary starts with "The runner
  was stopped (SIGTERM)"; its handler exits 1, so the exit code cannot tell). A result with
  `partial_branch` never counts. Any other ending is a real failure, handled as before. Matching
  the SIGTERM summary text couples orchestrator and runner; both live in this repository and the
  constant names the runner function. The runner is unchanged.
- **Restart, not retry.** 2 restarts, 10 s then 30 s apart (constants, not settings: the cap only
  guards against a node that keeps killing pods). A task keeps its status `starting` and its
  slot, and keeps `attempt`: the Job name gets `-r<n>` (`jobs.sandbox_name` uses the stored
  `tasks.job_name`), so the count needs no column and the task page shows no extra attempt. The
  backoff is read from the time of the last "sandbox restarted" event. A chat turn goes back to
  `queued` and gets a new Job name through `turn` (so `turn` counts sandbox starts, not only agent
  answers); its restarts are the `restart` chat messages since the user's last message, so every
  new message has a fresh budget. Neither needs a migration.
- **Nothing to save.** An early death is by definition before the agent started, so the loop skips
  the "does the work branch exist" lookup and the runner had nothing to push (its `SAVE_ENABLED`
  is only set at the agent step).
- **Base branch check** (`branches.py`): on `POST /api/tasks`, the task form, `POST /api/scopes`,
  the Scope form and Create task. `GitHost.branch_exists` first (one exact lookup); only when it
  says no, the branch list (`GitHost.list_branches`, `GET /repos/{repo}/branches`, paginated, at
  most 10 pages of 100) for a case-insensitive match. 422 `unknown_branch` with `branch` and
  `suggestion` in the JSON (`ServiceError.details`). A Git host error never blocks: it is logged
  as a warning and the task is accepted. Rerun, Start now and revisions are not re-checked: their
  branch was checked at submit time or the task already ran on it.
- **One-click fix.** The forms resubmit with `base_branch_fix=<suggestion>`, which wins over the
  text field (the same pattern as `start_after_click`). Create task on a chat with a wrong branch
  re-renders the chat page with the error and a form carrying the same fields plus the fix; the
  fix becomes the chat's base branch too. The API takes `base_branch` on `POST /api/scopes/{id}/task`.
- **Branch suggestions.** `GET /api/repos/{owner}/{name}/branches` (allowed repositories only),
  cached in memory per repository for 60 s; the forms fill a `<datalist>` from it with a few lines
  of JS when the repository changes. A cache in memory is fine here: nothing depends on it for
  correctness, and a miss only costs one more API call.
## Usage figures per attempt

Time, turns, tokens and the API-equivalent cost of every run, so `max_turns` (400) and the
timeouts (wavework 6 h) can be tuned from data.

- **Per attempt, in a new table** `task_attempts` (migration 0007), not columns on `tasks`: a task
  has many attempts (answers, run again or continue, revise, plan limit resumes), and the tuning
  questions are about single runs. A row is opened where `tasks.attempt` is set (`repo.py`), with
  the trigger; the worker sets `started_at` (slot), `pod_started_at` (container start time from the
  pod status, else when the worker saw it) and ends it once: from the runner's result, else in
  `_finish` (reason: the failure reason or status), or on cancel. Later calls change nothing, so the
  PR step after `ok` keeps `ok` as the end reason. Tasks running during the upgrade get a row with
  trigger `unknown` when their attempt starts or ends.
- **Field names verified in the CLI source** (Claude Code 2.1.332, the zod schema of the
  `result` message; the runner pins 2.1.311, where `modelUsage` and `total_cost_usd` already
  existed: the entrypoint's failure-sample filter strips `.modelUsage` from real results):
  `num_turns`, `duration_ms`, `total_cost_usd` ("an estimate, not a billing statement"),
  `usage` ("MAIN AGENT LOOP ONLY … Prefer modelUsage for token/cost accounting") and
  `modelUsage` (per model `inputTokens`, `outputTokens`, `cacheReadInputTokens`,
  `cacheCreationInputTokens`, `costUSD`; covers the main loop, Task sub-agents and internal
  calls). So the runner sums `modelUsage` and takes `total_cost_usd`; `usage` is not used. A `-p`
  run is one query, so the last result event of a session carries its totals. The kept captures in
  `runner/tests/fixtures` had their usage removed, so `usage.from-source.jsonl` is built from that
  schema, not captured.
- **Sessions are summed per attempt** (wavework: text-to-task and next-task). `turns` is the sum;
  `peak_turns` the most of one session, since `--max-turns` applies per session.
- **Without a result event** (time limit, SIGTERM) the runner estimates from the assistant messages
  (each `message.id` once, the last copy; sub-agent messages add tokens, only main-loop messages
  count as turns), with no cost, and marks the figures `partial`. A pod that ends without any
  termination message (killed, OOM) has no figures: the row's usage columns stay null and the page
  says "unknown". A cancelled running attempt also stays unknown: the sweep deletes its pod
  without reading a result.
- **"API-equivalent cost"** everywhere, with a note that subscriptions are not billed per token.
- **Run time** is pod start to end; the queue wait (queued to slot) is shown separately.
- **Admin summary** covers attempts that got a slot and ended in the last 30 days, per pipeline,
  computed in Python (nearest-rank percentiles). Hints: a limit hit by at least 10% of runs, or
  headroom when at least 10 runs stayed under half of the limit.
- **Metrics:** histograms and counters are observed when an attempt ends (in the process that ends
  it), and `taskpod_attempts_last_30d` is read from Postgres at scrape time. `end_reason` labels
  are limited to the known codes (`other` for anything else).
## Wavework progress on the task page

BUILD_SPEC 10.5 and 10.6: the task page of a wavework task shows waves, beads and sub-agents.

- **Where the data comes from.** wavework's dashboard (which records waves explicitly through
  `record.mjs`) is off in pods, so nothing states the waves. The runner reads them from what it
  already has: the `next-task` session's stream-JSON and beads. `runner/waves.jq`, included by
  `condense.jq` (now run with `-L <lib dir>`), prints `TASKPOD_WAVEWORK <json>` lines while
  `TASKPOD_WAVE_EPIC` is set, which `wavework.sh` does for `next-task` only. Extraction in the
  runner keeps the full stream out of the database; the stateful part (waves, states, durations)
  is in the orchestrator (`taskpod/wavework.py`), so it can be re-derived from stored events and
  tested without images. No table or migration: the lines are ordinary `task_events`.
- **Verified formats** (Claude Code 2.1.332 on this machine, by reading the CLI bundle and real
  wavework transcripts; a live headless session was not run for this):
  - Sub-agents are `tool_use` blocks named `Agent` (older CLIs: `Task`) with `description`,
    `subagent_type`, `prompt`; wavework's implementer prompt starts `Implement bead <id>`
    (next-task-plan's hand-off template), reviewers get `Bead: <id>` and a "Review <id>" description.
  - The result is a `tool_result` for that call id; the user message's `tool_use_result` carries
    `status` (`completed`, `async_launched`), `agentId` and `totalDurationMs`, and the text ends with
    `agentId: <id>`. That is how an agent result is recognised without state in jq.
  - A background agent finishes with `{"type":"system","subtype":"task_notification","task_id",
    "tool_use_id","status","summary",...}` (stream-JSON), interactively a `<task-notification>` user
    message with `<tool-use-id>` and `<status>`; both are handled. The sandbox sets
    `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, so agents normally run in the foreground.
  - Review rounds go back to the implementer with `SendMessage` `{"to": <agentId>}`.
  - next-task commits each child as `<child title> (<child-id>)` (next-task step 6), closes with
    `bd close <id> "<reason>"` and blocks with `bd update <id> --status blocked`.
  - beads 1.4.2 (`taskpod-runner-wavework`): `bd list --parent <epic> --all --brief --limit 0 --json`
    returns an array of `{id, title, status, dependencies: [{depends_on_id, type}]}`; `blocks`
    dependencies order the waves. Without `--all` closed children are left out, without `--limit 0`
    at most 50.
- **Only the top-level session counts** (`parent_tool_use_id` null): a sub-agent's own `git commit`
  or `bd` call is not progress. A `git commit` command counts as the commit when it is issued, not
  when it succeeds (the jq filter has no state); a failing commit is retried by next-task anyway.
- **Waves are inferred**, as next-task runs them: a new wave starts with an implementer for a bead
  in no wave once every bead of the current wave is committed, blocked or failed. The total is an
  estimate (`~N`): waves so far plus the longest blocking chain among beads not started. File-set
  overlaps that push a bead to a later wave are not visible, so the estimate can be low.
- **Live updates** use the existing SSE stream: a `waves` event with the panel's HTML (same Jinja
  template as the page, so there is one renderer) after the lines that changed it and on status
  changes. Running durations tick in the browser (`data-since`). The progress lines are hidden in
  the step log; links in the panel open the step and scroll to the sub-agent's `tool: Agent …` line.
- **Privacy.** The lines carry ids, titles (cut to 160 characters), descriptions and agent types,
  never prompts or reports, and go through the same redaction as every log line.

## Keep the work of a failed run

A run that ended at the plan limit, the turn limit or the Job deadline, or whose pod was killed,
lost everything the agent wrote. Now the runner saves it, and the next attempt continues on it.

- **What is saved.** Any non-`ok` result after the agent started (plain: the `claude` step;
  wavework: `next-task`, not `text-to-task`, which writes only beads) commits the working tree as
  `WIP (taskpod): <title>` with the reason and the `Task:` trailer, `--no-verify` so a project's
  commit hooks cannot reject unfinished code, and pushes it to `TASKPOD_WORK_BRANCH`. The target is
  always `<sha>:refs/heads/$TASKPOD_WORK_BRANCH`, never forced; the runner refuses when the work
  branch equals the base branch. For wavework the waves already pushed to the local origin are
  merged in first, so finished and half-done waves both survive. Sub-agent worktrees are not saved.
  No PR is opened. The termination message gets `partial_branch` and `commit`. The result is
  written before the push, so a pod killed mid-push still reports its real result.
- **Not for revisions.** A revision runs on an open PR's branch; WIP commits there could be merged
  by accident. The orchestrator sets `TASKPOD_SAVE_PARTIAL=0` for tasks with a PR, and the runner
  then saves nothing (as before).
- **Timeout without depending on SIGTERM.** A pod killed by `activeDeadlineSeconds` is deleted;
  its termination message is often gone before the loop reads it. So the orchestrator passes the
  deadline as a Unix time (`TASKPOD_DEADLINE`, Job creation time + pipeline timeout) and the runner
  stops the agent `TASKPOD_SAVE_RESERVE_SECONDS` (120) before it, saves the work and ends with the
  new result code `timeout`. `activeDeadlineSeconds` stays the hard limit. Image pull time counts
  against both, as before; clock skew between orchestrator and node shifts the soft deadline.
- **SIGTERM** (deadline, cancel, node drain): bash as PID 1 now traps it. The handler runs within a
  second (run_claude waits in 1 s steps), stops the session's process group, makes one push attempt
  of at most 10 s, writes the result and exits. `terminationGracePeriodSeconds` went from 5 to 20,
  which still keeps a cancelled task's pod gone within 30 s (M2 test 6). On DeadlineExceeded the
  loop now waits for a still-terminating pod (at most timeout + grace + 60 s after the start) and
  reads its result. Since the runner cannot tell a cancel from a deadline, a cancelled run's work
  is pushed too; the orchestrator does not record it (the task is already `cancelled`), and the
  branch cleanup removes it like any other work branch.
- **When the result is lost anyway** (deadline with the pod already gone, a crash without a
  termination message), the loop asks the Git host whether the work branch exists
  (`GitHost.branch_exists`, `contents: read`) and records it as partial work if so.
- **No new column.** The revise feature's `tasks.continue_branch` and runner variable
  `TASKPOD_CONTINUE_BRANCH` already mean "the next attempt starts from this branch". A failed or
  paused run that pushed partial work sets `continue_branch` to its own `work_branch` (any other
  branch a runner reports is ignored). "Partial work" is: `continue_branch == work_branch`, no
  PR (with a PR, `continue_branch` means a revision), branch not deleted by the cleanup.
- **Next attempt.** The plan limit resume keeps the work branch and so continues on it by itself.
  "Run again" continues by default (same work branch); "Start fresh" (`fresh=1`) takes the old
  path with a new `…-r<n>` branch and clears `continue_branch`. The old branch is then no longer
  recorded on the task, so the cleanup does not delete it; it stays on the remote until someone
  deletes it (accepted: the user chose to leave it). A continued attempt's prompt gets an "Earlier
  partial work" section; a revision's prompt is unchanged.
- **Continuing** uses the revise mechanics: the runner clones the work branch and pushes on top.
  A continued run that adds nothing ends `no_changes`, as a revision does, and the task keeps its
  partial work for the next try. The branch is based on the base as it was in the first run; it is
  not rebased.

## Backend tests in the sandbox

Projects whose backend tests start PostgreSQL through Testcontainers (a Spring Boot app with
`@ServiceConnection`, a Python app with `testcontainers.postgres`) cannot run them in a sandbox:
no Docker. The in-pod PostgreSQL ("Test database and time zones" below) was there, but nothing
told the project's tests to use it, and the data could grow to 6.5 GB of a 10 GiB pod.

Checked against the official docs (November 2026):

- **Testcontainers Java has no "use an existing service" or "skip" setting.** Its configuration
  (env `TESTCONTAINERS_*`, `~/.testcontainers.properties`) covers the Docker host, Ryuk, image
  overrides and startup checks only; `DOCKER_HOST` still needs a Docker daemon. The `jdbc:tc:`
  URL always starts a container (host and port are ignored). JUnit 5's
  `@Testcontainers(disabledWithoutDocker = true)`: "Whether tests should be disabled (rather than
  failing) when Docker is not available".
- **Testcontainers Python**: same, only Docker socket, Ryuk and registry settings.
- **Spring Boot**: `@ServiceConnection` connection details "take precedence over any
  connection-related configuration properties", so `SPRING_DATASOURCE_URL` from the environment
  (property source 5, above `application.properties`) cannot redirect a test that declares the
  container; the container must not be declared. `@DynamicPropertySource` and
  `@TestPropertySource` rank above environment variables.
- **pytest-postgresql** has `postgresql_noproc` for an existing server (host, port, user,
  password, dbname via fixture, flags or ini).

Choices:

- **No `TESTCONTAINERS_*` variables are exported**: none of them helps without Docker. The agent is
  told there is no Docker and not to try, and to use the project's own external-database switch.
- **Exported**: `TASKPOD_POSTGRES_URL` (unchanged), `TASKPOD_POSTGRES_JDBC_URL`
  (`jdbc:postgresql://127.0.0.1:5432/postgres?user=taskpod`), `DATABASE_URL` (common convention)
  and `PG*`. `DATABASE_URL` and `PG*` only when not already set, so `sandbox.env`/`repoEnv` win.
  No `SPRING_DATASOURCE_*`: it would change every Spring app's tests, including ones that use
  another database on purpose; a repo can set it through `sandbox.repoEnv`.
- **`sandbox.env` and `sandbox.repoEnv`** (plain values, JSON to the orchestrator): a switch such
  as `SPRING_PROFILES_ACTIVE=taskpod` per repository. Names Taskpod sets itself are rejected in
  the chart (`checks.yaml`) and again in the orchestrator's config. `TASKPOD_EXTRA_ENV` lists the
  added names, and the agent's instructions repeat them.
- **The target repository decides**: Taskpod does not patch test setups. README "Tests with a
  database" has the patterns. The agent may change the test setup only if the task asks for it,
  otherwise it names the tests it could not run.
- **Instructions**: one `SANDBOX_NOTE` built by the entrypoint after the database started (or
  failed), used by the plain task prompt and wavework's `--append-system-prompt`.
- **Disk**: on top of `fsync`, `synchronous_commit`, `full_page_writes` off (PostgreSQL
  "Non-Durable Settings"): `wal_level=minimal` (needs `max_wal_senders=0`, else the server does
  not start), `max_wal_size=256MB` and `min_wal_size=32MB` instead of 1 GB/80 MB. The docs
  recommend a larger `max_wal_size` for speed; we trade some checkpoint I/O for disk, and it is a
  soft limit. `temp_file_limit=2GB` per process cancels a runaway query instead of filling the
  pod. Table data itself is not capped: tests that keep creating databases should drop them, and
  the agent is told so.
- **Maven and Gradle proxy**: neither reads `HTTPS_PROXY` (Maven's proxy guide documents only
  `settings.xml`; Resolver's system-property mode is off by default and "not recommended"). The
  entrypoint writes the egress proxy into `~/.m2/settings.xml` (an `http` and an `https` entry)
  and `~/.gradle/gradle.properties` (`systemProp.http(s).proxyHost/Port`), unless the image has
  them. `nonProxyHosts` keeps `localhost|127.0.0.1` direct.

## Start after and overlap warnings

Two tasks on the same repository ran at the same time, both changed the migrations and a shared
function, and their PRs conflicted. A task can now wait for another one (BUILD_SPEC 7, 8, 9, 15).

- **`waiting` plus a dependency, not a new status.** A task that starts after another one is
  `waiting` with `depends_on` (the task) and `depends_pending` (`done` or `merged`). `waiting`
  already uses no slot, and Start now and Cancel already work on it; a new status would have to be
  added to every list of statuses for nothing. The worker only releases `waiting` tasks whose
  `depends_pending` is set, so other `waiting` tasks (Save for later, and a later `resume_at`
  for plan limits) are left alone. `depends_pending` is cleared when the task is released, started
  by hand or run again; `depends_on` stays as a record ("Set to start after …").
- **Own tasks on the same repository only.** Tasks are visible only to their submitter and admins,
  so a dependency on someone else's task would show a task the user cannot open. There is no team
  model yet; the overlap warning likewise lists only the user's own tasks. The base branch may
  differ (it does count for the warning).
- **Finished means `done` (PR opened) by default, or `merged`.** `merged` is what avoids the
  conflict: the dependent run clones the base branch after the first change is in. The worker asks
  the GitHub App (`GET /repos/{repo}/pulls/{n}`, token with `pull_requests: read`) at most every
  60 s and only while some task waits for a merge, once per PR. Polling, since the cluster has no
  inbound webhooks. A PR closed without merging is not detected: the task keeps waiting and the
  user starts or cancels it.
- **A failed or cancelled dependency** cancels the waiting task with an explanation (changed from
  "leaves it waiting", which left tasks stuck forever with no event). Run the dependency again,
  then run the task again.
- **Cycles** can only arise when a dependency is set on an existing task
  (`POST /api/tasks/{id}/start-after`); the chain from the chosen task is walked and a cycle is
  rejected with 422 `dependency_cycle`. A new task cannot be part of a cycle.
- **Overlap warning without blocking.** `POST /api/tasks` returns `overlaps` (the user's other
  unfinished tasks on the same repository and base branch). The task form lists them with a
  one-click "Start after this" (it submits the form with the dependency); the browser filters the
  list by the chosen repository and base branch. The task page of a `queued` or `waiting` task
  without a dependency shows the same list with "Start after" buttons, which also covers API and
  no-JS submissions. A queued task may be promoted before the user clicks; then only Cancel is left.
- **Not built (follow-up):** basing the new run on the dependency's PR branch (a stacked PR).
  The PR would target a `claude/…` branch, and a squash merge of the first PR leaves duplicate
  commits in the second; "after merged" covers the conflict case without that.
- **Migration `0004`.** Other branches in flight may also add a `0004`; whichever merges second
  renumbers its revision and `down_revision`.

### A stopped dependency does not cancel its dependents (2026-12-20)

- **Stopped is not failed.** One stop cancelled a whole chain of tasks that then had to be started
  again one by one. They now wait until the stopped task is done, dismissed or cancelled.
- **Run again keeps "start after"** when the other task can still finish. Dropping it started epics
  whose base branch lacked the work they build on. Start now still skips the wait.

## Resume after the plan limit

A run that hit the plan limit used to fail with `plan_limit`, and the task had to be queued
again by hand once the limit reset. Now it pauses and resumes on its own (BUILD_SPEC 9).

- **Reset time from the CLI.** In Claude Code 2.1.332 the `rate_limit_event`'s
  `rate_limit_info` has an optional `resetsAt` (unix seconds; the SDK schema says so, and its
  `unifiedWindows.<window>.resetsAt` too). `runner/resets.jq` reads it from the last rejected
  event, then from a rejected window, then from the older `usage limit reached|<epoch>` result
  text, and the entrypoint puts it into the termination message as `resets_at`. Confirmed from
  the CLI source, not from a real limit hit, like `plan_limit` itself; the `from-source` fixture
  now carries a `resetsAt`. The text "resets 6pm" has no date or time zone and is not parsed.
- **Resume time:** the reported reset plus one minute against clock skew. A reported reset in the
  past means "now" (plus the minute); one more than 8 days away is not trusted. Without one,
  `TASKPOD_PLAN_LIMIT_RETRY_SECONDS`, default 1 hour. A shorter delay than the 5-hour window,
  because the window may have started long before the hit; a retry that hits the limit again
  costs one pod start and a clone, since the CLI is refused at its first request.
- **Cap:** `TASKPOD_PLAN_LIMIT_MAX_RESUMES`, default 6: with the 1-hour fallback that covers a
  whole 5-hour window. When a task has been paused that often, the next `plan_limit` fails it as
  before, with "Gave up after N automatic resumes." `0` turns the feature off. Run again resets
  the count.
- **`waiting` with `resume_at`, not a new status.** It behaves like a held task (no slot, Start
  now, Cancel), so the status, filters and API stay as they are. New columns `tasks.resume_at`
  and `tasks.plan_limit_resumes` (migration 0004). A held task (Save for later) has no
  `resume_at` and is untouched by the loop.
- **Next attempt, same work branch.** Resuming increments `attempt` (the Job name contains it),
  and keeps the work branch. A run stopped by the limit pushes its partial work there and the
  resume continues on it ("Keep the work of a failed run"). The summary of the
  stopped run (the limit message) goes into the pause event, not into `tasks.summary`.
- **The user's other tasks wait too.** The limit belongs to the user's plan, so the loop starts
  none of a user's `queued` tasks while one of their tasks is paused with a `resume_at` in the
  future. This is derived from the paused tasks, so there is no per-user state to keep in sync:
  Start now or Cancel on the paused task lifts the hold at once. Tasks already running are left
  alone; they pause on their own if they hit the limit. Scoping chats are not held back.
- **Display:** "Paused: plan limit, resumes at HH:MM UTC" (with the date when it is more than
  20 hours away) on the task page and list. Times are UTC like the rest of the UI. The live task
  page reloads when the task enters or leaves `waiting`, so the header and buttons are
  server-rendered; the log marks the stopped attempt as ended ("plan limit").
## Continue once after the time limit (2026-12-20)

- **Once, and only on saved work.** Six of nine timed-out runs finished on the next attempt, which a
  person had to start. A second timeout in a row points to a task that is too large or stuck, so it
  fails then. Each continuation can use the plan for a whole time limit again.
- **Counted from `task_attempts`, no new column:** the attempts with trigger `timeout_resume` since the
  last one a person started.

## Several Claude accounts per user (2026-12-06)

A user can save up to three extra Claude plan tokens next to their token. A run uses the first
account whose plan limit is not reached; when it hits the limit, it continues on the next one.

- **Storage.** The token stays account 1 (`users.has_token`, Secret `taskpod-user-<id>`), so
  nothing changes for one account. Extra accounts are `claude_accounts` rows (slot 2 to 4, a
  name, saved/expiry time) with the token in Secret `taskpod-user-<id>-<slot>`, encrypted with
  vault purpose `claude-account-<slot>`: a stored value cannot be moved to another slot or used as
  the main token. Extra accounts need the main token and are not offered in `api_key` mode (API
  keys have no plan limit). The startup check removes rows whose Secret is gone, as it does for
  the token.
- **Limit state per account, not derived from paused tasks.** `users.token_limited_until` and
  `claude_accounts.limited_until` hold the resume time a `plan_limit` result gave (reset plus the
  margin, or the retry delay). With several accounts the hold can no longer come from the paused
  tasks: a task that moved on to account 2 is not paused, yet account 1 is still at its limit.
  Migration 0019 carries the old hold (latest `resume_at` of a paused task) over to the token.
  The loop starts none of a user's queued tasks while all of their accounts are limited.
  `tasks.claude_slot` / `scope_sessions.claude_slot` record the account of the current run.
- **Switching** ends the attempt like a pause and queues the next attempt at once ("switched
  Claude account"), on the same work branch, so partial work carries over as with a resume. It
  does not count as an automatic resume: the cap is about waiting for resets. When no other
  account is free, the task pauses until the first of the resets, not the one it just hit.
- **Start now** on a paused task clears the limits of all of the user's accounts: the user says
  the limit is over (e.g. extra usage bought). Cancel no longer lifts the hold; the limit is real.
- **Scoping chats** use the same choice. A turn that hits the limit marks the account and, when
  another one is free, asks to send the message again.

## Revise from PR review

- **A new attempt of the same task, not a new task.** A task is one PR: `work_branch` is unique
  per task and the PR link, summary and log belong to it. A revision requeues the task as its next
  attempt (like an answered question round) and keeps `pr_url`, so the task page shows every round
  as an attempt. A new linked task would need a second row with the same work branch.
- **`tasks.continue_branch`** (migration 0004) names the branch the next attempt starts from; the
  Job passes it as `TASKPOD_CONTINUE_BRANCH`, and the runner clones it instead of the base branch
  and pushes the work branch on top of it (a fast-forward, never forced). It is generic on purpose,
  so other features that continue earlier work can set it. A revision sets it to `work_branch`.
  For wavework, the local bare origin's base branch is pointed at the continued branch, so
  wavework's own push to `origin/<baseBranch>` lands on top of it. The `claude/**` ruleset is
  unaffected: the App only ever pushes the existing `claude/...` work branch.
- **`tasks.revised_at`** is the cutoff for "already addressed": a revision sends only feedback
  created after the previous revision request (GitHub's `created_at` against the orchestrator
  clock). Feedback written while a revision runs goes into the next one. Edited old comments are
  not sent again.
- **Feedback is read at submit time** through the App with `pull_requests: read`, and the revision
  request (feedback plus the submitter's text) is stored as a `revision` event: the prompt of the
  attempt is built from it when the Job is created, as question rounds are. Pending and dismissed
  reviews and approvals without text are left out; review comments whose `position` is null are
  marked outdated. At most 10 pages of 100 per list, each item cut at 5,000 characters, all
  feedback at 60,000.
- **Only authors with write access** (`author_association` `OWNER`, `MEMBER`, `COLLABORATOR`)
  are sent to the agent. On a public repository anyone can comment, and the run uses the
  submitter's Claude seat and a push token: a stranger's comment must not steer it. Bots without
  that association (for example review bots) are left out too; the submitter can paste their
  points as instructions.
- **Refusals:** merged (`pr_merged`) or closed (`pr_closed`) PR, a PR whose head is no longer the
  work branch (or a fork's branch of the same name), and a request with neither new feedback nor
  instructions (`nothing_to_revise`). Submitter only, as for Run again.
- **Revisable states:** `done`, and `failed` or `cancelled` with a PR (a revision that failed).
  Run again stays limited to tasks without a PR. A revision that changes nothing fails with
  `no_changes`; the PR stays as it was.
- **The PR comment** is posted with `pull_requests: write` (GitHub accepts either the issues or
  the pull requests permission for issue comments on a PR; the App has no `issues` right). It
  starts with `<!-- taskpod-revision task=<id> attempt=<n> -->`: the client checks for it before
  posting, so a restart does not comment twice, and feedback reading skips it. If commenting
  fails, the task fails with `pr_failed`; the commits are on the PR already.
- **No GitHub trigger.** The cluster is LAN-only, so there is no webhook or `@taskpod` comment
  command; only the button and `POST /api/tasks/{id}/revise`.

## No background commands in a session

A wavework task started its test suite in the background and ended its turn to wait. Claude Code
would have resumed, but `run_claude` stops a session 60 s after a result event, so the task failed
with "next-task stopped before pushing". The image sets `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`
and long Bash timeouts (15 min default, 50 min max; the Job deadline still applies), and denies
`ScheduleWakeup`, `Monitor` and `CronCreate` through managed settings. Checked with Claude Code
2.1.311: the tools are gone from the session's tool list.

## AppArmor and the bundled Postgres

The cause of the crash recovery hang described under "Postgres storage and log retention": on
Ubuntu 26.04 nodes (kernel 7.0, `kernel.apparmor_restrict_unprivileged_unconfined=1`, k3s 1.37)
container processes run as `cri-containerd.apparmor.d//&unconfined`, and that profile does not
allow signals to the stacked label. Postgres processes cannot signal each other: recovery never
finishes, autovacuum never starts, and shutdown is not clean. In test pods signals were denied
with the default profile, also with `allowPrivilegeEscalation: true`, and worked with `Unconfined`.

- **`postgres.appArmorProfile`**, empty by default. Not `Unconfined` by default: Pod Security
  `baseline` rejects it, and most clusters do not need it. The pod keeps non-root, seccomp and no
  capabilities.

## Browsers in the sandbox

Replaces "browsers are not included" below.

- **System libraries and fonts** for Playwright's Chromium and Firefox are in the runner image.
  The browser itself belongs to the project's Playwright version and is downloaded per task, so
  any repo works without its own image. WebKit's libraries are left out. The plain runner image
  has no Node.js; repos that need it use a custom image.
- **Egress:** `cdn.playwright.dev` and `playwright.download.prss.microsoft.com` are allowed by
  default. Newer versions redirect Chromium to `storage.googleapis.com`. Anyone can own a bucket
  there, so it stays opt-in through `egress.extraHosts`.
- **`NO_PROXY=localhost,127.0.0.1,::1`**, it was empty: Playwright checks its dev server's URL
  through the proxy, and the proxy's 403 counts as "already used".
- Checked under gVisor with the proxy: Playwright 1.55.0, 1.58.0 and 1.65.1, Chromium and Firefox,
  with a local web server (1.58.0 and 1.65.1 need `storage.googleapis.com`).

## Test database and time zones in the sandbox

A wavework task on a project whose backend tests use Testcontainers stopped before
implementing anything: the sandbox has no Docker (and must not: no privileged pods, no
Docker socket), no system time zone data, and no browser for e2e tests.

- **`tzdata`** is in the runner image.
- **Throwaway PostgreSQL 16 with PostGIS 3** (Ubuntu's `postgresql-16-postgis-3`) is in the
  runner image. The entrypoint starts it before either pipeline, as the runner user, data in
  `/work/postgres`, listening on 127.0.0.1:5432 only, trust auth, fsync off. It exports
  `TASKPOD_POSTGRES_URL` and `PG*`, and the prompts tell the agent it exists. It lives as long as
  the pod, so nothing persists between tasks. A custom image without it, or a failed start, only
  logs a warning. Always on: it costs about two seconds and some memory per task, a setting
  was not worth it.
- **Projects opt in on their side**: their test setup uses `TASKPOD_POSTGRES_URL` when it is
  set instead of starting a container.
- **Cost:** the runner image grows from 1.04 GB to 1.62 GB, mostly PostGIS's GDAL dependencies.
- **Browsers for e2e tests are not included.** They are project-specific and large; a project
  that needs them needs its own runner image.

## Postgres storage and log retention

Found on a self-managed cluster: the bundled Postgres sat in crash recovery and every pod that
needs the database failed with it. The volume was not full (42%, 17M of WAL), so the cause is
still open. The retention and volume size changes prevent a full volume later, they did not
cause this incident.

- **`task_events` retention.** The spec has no retention for log lines, so the table only grew.
  Housekeeping now deletes the log lines of `done`, `failed` and `cancelled` tasks that finished
  more than `sandbox.eventRetentionDays` (default 30, `0` keeps them) ago. The task row stays, so
  the task list, status, failure and PR link are unchanged; only the live log of old tasks is
  empty. It deletes in batches of 10 000 rows so a run never writes a large burst of WAL.
  Postgres reuses the freed space after autovacuum; the files on disk do not shrink.
- **Volume default 20Gi** instead of 5Gi. A StatefulSet's `volumeClaimTemplates` cannot change,
  so the chart looks up an existing `taskpod-postgres` and keeps the size it was created with;
  `helm upgrade` on an existing install does not fail. To grow an existing volume, edit the
  volume claim (needs `allowVolumeExpansion` on its StorageClass).
- **Postgres resources** (`postgres.resources`): requests 100m CPU / 256Mi, limit 1Gi memory.
  Without them the pod was BestEffort and the first to be killed under node memory pressure.

## After release: scoping chats

- **A Job per turn instead of a long-lived pod** (BUILD_SPEC 15.1). A pod that waits for the
  next message would need a channel from the orchestrator into the sandbox, which the network
  policy rules out on purpose, and it would hold a sandbox slot while the user thinks. A turn
  costs a clone and a cold start (about 10 to 30 s before the model starts), which is fine for a
  chat where the agent reads code anyway.
- **The whole conversation in every prompt, no session resume.** Resuming a Claude Code session
  would mean carrying its session files between pods. Re-sending the conversation and the draft
  keeps the sandbox stateless; the agent re-reads the files it needs. Chats are short, so the
  prompt stays small.
- **Read-only Git token** (`contents: read`), the edit tools disabled, and no push step. The
  agent can still run shell commands to read code; anything it changes stays in the pod.
- **Plain runner image** for every repository: scoping only reads, so it doesn't need
  wavework's Node and beads. Beads data isn't bootstrapped in the scope pod.
- **Private chats.** Admins see all tasks but not other users' chats: a chat is a draft, not
  work submitted to the team.
- **One running turn per user.** A turn is short; this keeps a user's chats from taking more
  than one sandbox at a time, on top of their task slots.

## After release: CI-style task page

- **Steps are log lines, not a column.** Runner and worker print `TASKPOD_STEP <id> <title>`
  markers (BUILD_SPEC 10.6) and the page groups the existing event stream on the client. No
  migration, old task logs still display (as one "Set up sandbox" step), and the SSE stream
  stays the single live source.
- **Raw log.** `GET /tasks/{id}/log.txt` serves the full log as text; it is the fallback without
  JavaScript and the download link on the page.
- **Task list filters** (`/?status=active|needs_input|done|failed`) are computed from the
  visible tasks; the 5 s refresh keeps the filter.
- **No web fonts.** The new look uses the system font stack, so the page loads nothing from
  outside the cluster.

## After release: structured questions

- **Questions carry options** (BUILD_SPEC 10.5). The free-text box let answers drift from their
  questions: the first real round came back as `1. a / 2. a / 3. a / 3. a` for four questions.
  The wrapper prompt for `text-to-task` now asks for question objects with labelled options and
  one recommended option, and answers are stored per question id. Taskpod owns this format
  because the unattended wrapper prompt lives in `runner/wavework.sh`, not in wavework.
- **Lenient parsing.** The orchestrator normalizes whatever the planner sends instead of
  failing the task: plain strings become free-text questions, duplicate ids get positional
  ones, more than one recommended option keeps only the first, and at most 20 questions with
  8 options each are kept.
- **Marker backticks.** The runner used to delete every backtick on the marker line, which
  mangled question text that names code. It now strips only the backticks around the line.
- **Old answers keep working.** Plain-text answers (API, `taskpod answer`, tasks that were
  waiting during the upgrade) are stored and added to the prompt as before.
- **No-JS form.** The task page posts one `choice-<id>` and `note-<id>` field per question and
  works without JavaScript; `app.js` turns it into one question at a time with a review step.

## Release

- **Images and chart on GHCR** (decided with the project owner, §20 item 6). Pushing a tag
  `v<appVersion>` runs `.github/workflows/release.yml`. It builds the three images for amd64
  and arm64 and pushes them to `ghcr.io/csstk/taskpod-{orchestrator,runner,runner-wavework}`.
  It also pushes the chart to `oci://ghcr.io/csstk/charts/taskpod`. The workflow fails if the
  tag does not match the chart's `appVersion`. The images are public. GHCR creates new
  packages as private, so after the first release each package is switched to public once in
  its settings.
- **Chart image defaults.** `image.*.repository` now defaults to these GHCR images, and an empty
  `tag` means the chart's `appVersion` (previously `latest`). A plain install therefore needs
  only the git values.
- **Licensor:** Paul Bethge. The README carries the copyright line. `LICENSE` stays the
  unchanged Elastic text.
- **M5 managed cloud and on-prem runs:** deferred for v1 by the project owner. v1 ships with the
  kind results; the checklists in `docs/install-matrix.md` stay open.

## After M5: CI and security review

- **CI** (`.github/workflows/ci.yml`) runs on every push and pull request:
  - the orchestrator unit tests against a Postgres service;
  - both runner images, built and tested with the fake `claude` and `bd`;
  - `helm lint` and template renders (local, OIDC with ingress, and a rejected `bedrock`);
  - shellcheck and pyflakes.

  Images are built but not pushed; where to publish them is the owner's decision (§20 item
  6). The end-to-end suites need a cluster, a GitHub App and a Claude token, so they stay
  manual (`tests/e2e`).
- **CI found a test bug that macOS hid.** The runner tests bind-mount a repository owned by the
  host user. On Linux, git calls that "dubious ownership" and only accepts `safe.directory`
  from a real global config file. It strips `GIT_CONFIG_COUNT` for a local clone's
  upload-pack. Docker Desktop on macOS hides file ownership, so this never showed locally.
- **Security review of M2–M4.** Fixed, with tests:
  - an OIDC login whose `sub` matches a local password account (e.g. `admin`) is refused;
  - base branch names may not start with `-`, `.` or `/`;
  - a malformed `Last-Event-ID` header no longer causes a 500;
  - the proxy's NetworkPolicy also admits the release namespace, so the pre-upgrade hook can
    check through the proxy on enforcing clusters (verified on Calico).

  Checked and found fine:
  - template autoescaping and `textContent` in the live log;
  - CSRF on every write;
  - login CSRF (JSON-only body);
  - equal login timing for unknown users;
  - a new session on login;
  - the security headers and CSP;
  - RBAC scope.

  Accepted for v1:
  - no rate limit on login (generated admin password, 12-character minimum);
  - `/metrics` without login (counts only).

## M5

Results per cluster: [docs/install-matrix.md](docs/install-matrix.md). Decided with the project
owner: M5 ran on kind only, with two network plugins (kindnet and Calico). The managed cloud and
on-prem runs are a ready-to-run checklist in that file and stay open until such clusters are
available.

## M4

- **Cleanup lives in the reconcile loop, not a CronJob.** Every tick removes Jobs and per-task
  Secrets that no `starting`/`running` task owns. That covers M4 test 2, a Secret left behind
  by a crash. Every 5 minutes the loop also cancels `needs_input` tasks with no answer after
  `needsInputDays`, and deletes the remote work branches of failed or cancelled tasks without a
  PR after `branchRetentionDays`. It only deletes branches recorded in `tasks`, only ones that
  start with `claude/`, and each one only once (`tasks.branch_deleted_at`, migration 0002). The
  loop already holds the database and GitHub App credentials, so a CronJob would only have been
  a second component holding the same secrets.
- **Metrics.** `/metrics` (Prometheus) needs no login, like most exporters. It shows counts only:
  no task text and no user names. Counts by status, queue length and failures by reason are read
  from Postgres at scrape time. The duration histogram is recorded in the process that finishes
  the task.
- **Audit lines** are JSON log lines with `"audit": true` and an `action`: `task_submitted`,
  `job_created`, `task_<status>`, `task_cancelled`, `task_answered`, `token_saved`,
  `token_deleted`, `notice_accepted`, `user_created`, `login_rejected`, `branch_deleted`.
- **Licence:** Elastic License 2.0, the official text taken unchanged from Elastic's repository.
  Its limitation "You may not provide the software to third parties as a hosted or managed
  service" is the one §2 asks for. The project owner should still add the licensor's name
  wherever they publish it.
- **Usage notice:** `taskpod/notice.py` is the source. A test checks that the README,
  `NOTES.txt` and the spec carry the same four lines.

## M3

- **Install-time checks are in the chart templates, not the hook Job.** Helm only reports a
  failed hook as "job failed: BackoffLimitExceeded". A template `fail` shows our own message,
  which names the check and the fix. This covers required values, the GitHub App Secret, the
  OIDC Secret, the default StorageClass and the IngressClass; Chart.yaml `kubeVersion` covers the
  version. These checks use `lookup`, so they only run against a live cluster, not under
  `helm template`.
- **Checks that need pods run in two phases.** The pre-install/pre-upgrade hook checks the
  version, RuntimeClass, DNS for the Git host and `api.anthropic.com`. On first install the
  proxy doesn't exist yet, so it checks directly; on upgrade it goes through the proxy. The
  orchestrator runs the full set at startup and from the admin page. It checks sandbox access
  with a SelfSubjectAccessReview, and starts a probe Job in the sandbox namespace, under the
  real NetworkPolicies, to show that direct connections are blocked and that the proxy allows
  `api.anthropic.com` but denies other hosts. The sandbox namespace and its policies only exist
  after install, so the hook could not run that probe.
- **Where preflight lives.** The code is `orchestrator/src/taskpod/preflight.py`, not
  `preflight/preflight.py` as in the spec layout. The hook Job runs the orchestrator image
  (`taskpod preflight --phase hook`), and the orchestrator imports the same module for the full
  run, so one copy serves both.
- **kindnet does not enforce NetworkPolicy egress.** On kind's default CNI the sandbox's
  default-deny policy is created but has no effect: a sandbox pod reached github.com directly.
  Preflight detects this (`networkpolicy_enforced: warn`) and the task page shows a warning, as
  §13 requires. The enforcing branch of M3 test 4 runs on kind with Calico v3.31.2
  (`TASKPOD_E2E_CNI=calico` in `kind-up.sh`).
- **Squid in a container.** `max_filedescriptors 4096` is set because Squid sizes its descriptor
  table from the container's huge open-files limit and was OOM-killed at 256 Mi. The pod
  template's checksum covers the whole proxy config, so config changes roll the proxy.
- **The pre-upgrade hook does not fail on a broken proxy.** If the existing proxy can't reach
  `api.anthropic.com` but the cluster can, the hook warns instead of failing. Otherwise an
  upgrade that fixes the proxy would be blocked by the broken proxy. The full preflight after
  the rollout fails on a broken proxy.
- **Egress hosts (verified against code.claude.com/docs/en/network-config, 2026-11-17).** With
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` and `DISABLE_AUTOUPDATER=1`, the CLI needs
  `api.anthropic.com`, plus `platform.claude.com` for OAuth token handling on subscription
  accounts. Pods also get `ENABLE_CLAUDEAI_MCP_SERVERS=false` (otherwise claude.ai connectors
  route through `mcp-proxy.anthropic.com`) and `CLAUDE_CODE_DISABLE_ARTIFACT=1` (otherwise
  `*.frame.claudeusercontent.com`). The default allowlist is `api.anthropic.com`,
  `platform.claude.com`, the Git host and its API host. The proxy is Squid; it allows `CONNECT`
  to those hosts on port 443 only, with no plain HTTP and no caching.
- **Namespaces.** The release namespace is the system namespace (`helm install -n
  taskpod-system --create-namespace`). The chart creates the sandbox namespace and labels it
  `pod-security.kubernetes.io/enforce: restricted`.
- **Uninstall.** Helm removes everything it created except the Postgres volume claim. A
  pre-delete hook also removes what the orchestrator created at runtime, which Helm does not
  track: users' token Secrets, the preflight ConfigMap and leftover task Jobs. Two things make
  a reinstall on the kept volume work:
  - Postgres sets the role password to the newly generated one at startup (postStart, local
    socket).
  - The orchestrator clears `has_token` for users whose token Secret is gone. The tokens cannot
    be recovered anyway, because the master key was deleted.
- **The `admin` password always follows the generated Secret.** v1 has no page to change
  passwords, so `taskpod-generated` is the only source of the admin password. At startup the
  orchestrator resets `admin` to it whenever the stored hash no longer matches, e.g. after
  uninstall and a reinstall on the kept volume. That case was found by hand: the first M5
  Calico run had left the account with an old password nobody had any more.
- **The uninstall cleanup hook is best-effort.** It tries every deletion, prints errors and
  always succeeds, so it can never block `helm uninstall`. The first Calico run had a missing
  `delete` right on the preflight ConfigMap, which blocked the uninstall.
- **OIDC.** Authorization code flow with PKCE (Authlib). Users are created on first login from
  `sub`, `email` and `name`; the first user becomes an admin if there is no admin yet. With
  `auth.allowedEmailDomains`, `email_verified: false` is rejected. The redirect URI is
  `<TASKPOD_PUBLIC_URL>/auth/callback`. The chart sets that URL from `ingress.host`; without one,
  the request's own URL is used.
- **gVisor on kind** (M3 test 3): `tests/e2e/kind-gvisor.sh` installs runsc release 20251110.0
  (sha512-checked) into the kind node's containerd and creates RuntimeClass `gvisor`.
- **The kind setup is now the chart.** `tests/e2e/kind-up.sh` installs the Helm chart, and the
  M1 plain manifests (`deploy/dev`) are gone. `auth.cookieSecure: false` is set only there,
  because the tests reach the page over plain HTTP through a port-forward.
- **Not built:** a cleanup CronJob (see M4), and leader election. The orchestrator runs one
  replica, as §9 allows.

## M2

- **One process.** `taskpod serve` runs the FastAPI app (API and pages) and the reconcile loop
  together; §9 allows one replica in v1. `taskpod worker` still runs only the loop.
- **Model auth: subscription and `api_key`** (decided with the project owner). In `api_key`
  mode, users save an Anthropic API key (`sk-ant-api…`) instead of a setup token
  (`sk-ant-oat…`), and the runner hands the claude process `ANTHROPIC_API_KEY` instead of `CLAUDE_CODE_OAUTH_TOKEN` (since the security fixes: read from the mounted file `/secrets/claude/token` and passed through a file descriptor, not an env var of the pod).
  The entrypoint refuses to run with both set or with the wrong one. API keys have no
  `token_expires_at`; setup tokens get 365 days. An invalid key ends in `token_rejected`, which
  the e2e test checks with the real CLI. `bedrock` and `vertex` still fail at startup with "not
  implemented in v1".
- **Sessions.** Signed cookie (Starlette SessionMiddleware): HttpOnly, SameSite=Lax, Secure,
  12 hours. The login time is also checked on the server. Every login gets a new session and a
  new CSRF token.
- **CSRF.** Every state-changing request needs the session's token: the `X-CSRF-Token` header
  (API, HTMX) or a `csrf_token` form field (forms). `GET /api/me` and the login response return
  the token for API clients.
- **No acting for others.** Request bodies reject unknown fields with 422, so a forged `user_id`
  is refused, not silently ignored. Only the submitter can answer a task's questions. The
  submitter or an admin can cancel it. Other users get 404, not 403, so task ids don't leak.
- **Local admin.** The chart generates an `admin` password, and the app creates the `admin`
  account on startup if it does not exist. Admins create further accounts under Admin. There is
  no UI to change passwords yet.
- **Cancel within 30 s.** Pods get `terminationGracePeriodSeconds: 5`. Bash as PID 1 ignores
  SIGTERM, so the grace period is what limits how long a cancelled pod lingers.
- **Live log.** Server-sent events on `/api/tasks/{id}/events`, polling Postgres once a second,
  with `Last-Event-ID` support. The page uses a small script (`static/app.js`), and HTMX
  refreshes the task table. htmx is served from the app itself, and the Content-Security-Policy
  allows only `'self'`.
- **Extra endpoints beyond §8:** `GET/POST /api/admin/users` (create accounts) and
  `POST /api/admin/preflight` (run preflight now).

## M1b

**Acceptance: passed on 2026-11-14.** On kind (Kubernetes v1.37.0), wavework 0.3.1, beads
1.3.4 and Claude Code 2.1.311, `tests/e2e/test_m1b.py` passed (M1b tests 1–6 and a token
check). In the same run the M1 suite passed again (8/8). The run took 16 min.

Test 7 (questions longer than 4096 bytes), test 8 (two rounds of questions) and the limit and
timeout rules are covered in `runner/tests/test_wavework.py` and
`orchestrator/tests/test_worker.py`, because a real model decides on its own whether to ask,
how many questions and how long. An earlier end-to-end run was not valid: the Mac slept for
most of it, which froze the Docker VM and caused GitHub 401s (clock) and connection errors.
Run the suite under `caffeinate -i`.

### Headless check (M1b test 1): passed

On 2026-11-14, on a fresh clone of `csSTK/taskpod-e2e` with wavework 0.3.1 and beads, both
skills ran unattended under `claude -p` (CLI 2.1.311, model sonnet). `text-to-task` took 15 s.
`next-task` took 1 min 55 s and covered planning, an implementer sub-agent in a git worktree,
tests, the per-child and branch reviews, closing the beads and a fast-forward push. No human
input was needed.

The invocations the runner uses (`runner/wavework.sh`):

```
claude -p "/text-to-task <prompt>\n\n<unattended instructions: end with TASKPOD_EPIC <id> or TASKPOD_QUESTIONS <json>>" \
  --model <models.planning> --disallowedTools AskUserQuestion \
  --append-system-prompt "<unattended run: take each skill's default option, stop and report where it says so>" \
  --output-format stream-json --verbose --max-turns <TASKPOD_MAX_TURNS> --dangerously-skip-permissions
claude -p "/next-task <epic>"  (same flags, --model <models.orchestration>)
```

- **`--model` is required.** Both skills stop at once unless the session runs on the model
  that `.claude/wavework.json` names for planning or orchestration. The runner reads those
  models from that file (wavework's default is `opus`).
- **AskUserQuestion is disabled.** `text-to-task` asks through it when the scope is unclear,
  and `next-task` asks about CI at the end. With the tool disabled and the unattended system
  prompt, `text-to-task` reports a marker line instead, and `next-task` takes its default
  ("Skip").

### Push design: local bare origin instead of a baseBranch override (differs from the spec)

wavework writes `baseBranch` into the skill text at `wavework init`: `main` appears literally in
16 places across five skills. The spec's interim workaround, a local uncommitted override of
`baseBranch`, therefore changes nothing, and the skills would still push to `main`.

What the runner does instead:
- It makes `origin` a local bare copy of the base branch (`/work/origin.git`).
- wavework runs unchanged. It branches from `origin/<base>`, works in worktrees under `/work`,
  and fast-forward pushes the finished epic to the local `origin`.
- Only the runner then pushes the result to GitHub, as `refs/heads/<work branch>`.
- wavework has no code remote on GitHub, so it cannot reach the real base branch even if a
  skill tried.

Consequences:
- **The wavework change "push target override" is no longer needed.**
- **The task's base branch must equal wavework's `baseBranch`.** Otherwise the run fails with
  `error` before any model call.
- **Nothing reaches GitHub until the very end.** A run that stops part-way, or fails with
  `plan_limit`, leaves nothing on the work branch.
- **"No commits" depends on the epic.** If the epic is closed, the result is `no_changes`.
  Otherwise next-task stopped early (gate, blocked child, review), and the result is `error`
  with next-task's own report as the detail.

### Beads (differs from the spec)

beads 1.3 keeps issues in an embedded Dolt database. That database is git-ignored and syncs
through `sync.remote` (`refs/dolt/data` and a branch `__dolt_remote_info__` on the same GitHub
repo). `.beads/issues.jsonl` is only a passive export. **Beads are therefore not part of the
branch or the PR.**

Decided with the project owner:
- The runner runs `bd bootstrap` at the start.
- After a successful code push, it runs `bd dolt push`, so the epic, its children and any
  findings appear in the shared tracker.
- wavework closes beads before the PR is reviewed. That is accepted for now.
- On failure or `needs_input`, beads are not pushed.
- A failed `bd dolt push` only logs a warning, because the code is already pushed.
- A push that is refused because someone else pushed first merges and pushes again (2026-12-23), through
  `runner/beads-sync.mjs` since 2026-12-29. Two runs can give one ID to different beads (`<epic>.<n>` is counted
  per clone): this run's bead then gets a new ID. Before, `--strategy theirs` dropped it and mixed its labels into
  the published bead. When both sides changed the same bead, the published version still wins, and this run's
  close and new note lines are applied on top. The script is a copy of wavework's
  `templates/scripts/beads-sync.mjs`: the runner cannot rely on the version a repository has installed.

What this needs from GitHub: the App needs write access to `refs/dolt/data` and
`__dolt_remote_info__`. The planned ruleset that limits the App to `claude/**` has to allow
these two refs for repos on this pipeline.

### Other

- **No `npm ci` and no npm registry access.** wavework's skills and scripts run from the
  committed `.claude/` files ("Each run works in a git worktree, which has no node_modules").
  Repos whose tests need packages still need their registry on the egress allowlist (M3).
- **Dashboard.** wavework 0.3 has `dashboard.enabled: false`, which removes the
  `SessionStart` hook. With the dashboard enabled, the hook still runs but nothing can reach
  it. Repos on this pipeline should set it to `false`.
- **Runner image `taskpod-runner-wavework`** is the base runner plus Node 22.23.5 and beads
  1.3.4, both checksum-verified. `gh` is left out.
- **Retries.** Clone, push and the beads sync retry up to 3 times (5 s and 10 s apart), in both
  pipelines. The first in-cluster wavework run lost its finished work to a single TLS
  handshake failure on the final push.
- **Answers.** `taskpod answer <task> --answers …` stands in for `POST /api/tasks/{id}/answer`
  until M2. When a Job is created, the prompt is the task text followed by every earlier
  round of questions and answers, taken from `task_events`.

### Found in wavework (for the wavework maintainers)

- **Red-green check.** `red-green-check.sh` prints `SKIP app: unsupported` for `node:test`
  projects, so it checks nothing there. The orchestrator then judges red-before-green from the
  diff.
- **AI attribution trailer.** Commits carried `Co-Authored-By: Claude …` although
  `attribution.allowAiTrailer` is `false`. The skills point to a CLAUDE.md rule, and the
  attribution setting itself stays on.
- **Missing non-interactive mode.** wavework has no non-interactive mode for `text-to-task`.
  The wrapper prompt plus a disabled AskUserQuestion work, but a supported flag would be
  sturdier.

## M1

**Acceptance: all 9 M1 tests pass** (8 test functions in `tests/e2e/test_m1.py`, tests 1 and 2
combined) on 2026-11-14. Setup: kind v0.33.0, Kubernetes v1.37.0, isolation `plain`, Claude Code
2.1.311, GitHub App `taskpod-dev-csstk` on `csSTK/taskpod-e2e`. Runtime 8 min 17 s. Run again
after the result-mapping change: 8 passed in 10 min 5 s.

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
- **Result mapping** (`runner/result.jq`). When an API call fails, the CLI emits an assistant
  message with `is_api_error_message: true` and an `error` field, which takes one of a fixed
  set of values defined in the CLI. The real invalid-token capture has
  `error: "authentication_failed"`. Mapping, in order:
  - `error_max_turns` → `max_turns`
  - not `is_error` → `ok`
  - `authentication_failed` / `oauth_org_not_allowed` / `account_on_hold` → `token_rejected`
  - non-transient `rate_limit` / `billing_error` → `plan_limit`
  - any other `error` value → `error`
  - fallbacks without that field: 401/403 → `token_rejected`; a rejected `rate_limit_event`
    or usage-limit text → `plan_limit`

  The real captures are in `runner/tests/fixtures/`, with local paths and account usage
  numbers removed.
- **`plan_limit`: confirmed from the CLI source, not from a real limit hit.** In CLI 2.1.311,
  a 429 for a subscriber with rate limit info returns `error: "rate_limit"` with detail
  `usage_limit_reached`. A 429 from temporary capacity also uses `rate_limit`, but is marked
  transient; it maps to `error`, not `plan_limit`, so a busy API is not reported as the user's
  plan limit. The two `*.from-source.jsonl` fixtures follow that code and the real event
  shapes; they are not captures. The serialized name of the transient flag
  (`apiErrorIsTransient` vs `api_error_is_transient`) is not confirmed, so both are checked.
  Hitting a real limit on purpose would use up a user's plan, so it was not done.
- **Failure samples are kept automatically.** On any result other than `ok`, the entrypoint
  writes the final `result`, `rate_limit_event` and `api_retry` events (no message content)
  to the task log as `[taskpod] claude event: …`. The first real limit hit therefore leaves its
  exact output in `task_events`. Turn that into a fixture and drop the `from-source` one.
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

## Security fixes (2026-12-03)

- **Merges are pinned to the approved head.** `request_merge` stores `merge_head_sha`; the merge
  fails with "head moved, request again" if the PR's head or base changed, and passes the SHA to
  GitHub. Only Taskpod's own fix attempt may move the pin (to its own commit). Every merge waits
  120 s after the request or the last push so GitHub can register new checks.
- **Generated secrets are kept** (`helm.sh/resource-policy: keep`) and `secrets.existingSecret`
  can replace them, so GitOps / `helm template` installs don't regenerate the master key.
- **Ingress without TLS fails** unless `ingress.externalTls` or `ingress.allowInsecure` is set.
- **System NetworkPolicies:** Postgres accepts only the orchestrator; the orchestrator only port 8080.
- **Claude CLI** is installed as a checksum-verified binary of a pinned version instead of
  `curl install.sh | bash`.
- **Not done:** keeping the Claude credential out of the sandbox entirely (it needs a proxy that
  terminates TLS and adds the header) and narrowing the orchestrator's Secrets rights (it needs
  user token Secrets in their own namespace).

## Repositories from the App's installations (2026-12-04)

- **`git.allowedRepos` stays the boundary.** A wildcard entry lists the installed repositories it
  matches (cached a minute), so installing the App adds a repository without a Helm upgrade. The
  list is not editable in the UI: an admin account could otherwise widen what sandboxes reach.
- **Rulesets are offered as files to import, not created by Taskpod.** Creating them needs the
  App's *Administration: write* permission, which a compromised orchestrator could then use to
  drop them. The files bypass the App only for pull requests (`taskpod-sandbox`), and for promote
  releases always on the release branch (`taskpod-release`): GitHub cannot tell the
  orchestrator's token from the sandbox's, so that branch is open to the sandbox too.

## Tags restricted, proxy matches names only (2026-12-13)

- **`taskpod-tags` ruleset.** The branch rulesets never covered tags, so the sandbox token could
  push, move or delete a tag and start a repository's tag-triggered release workflow with its
  publishing secrets. Every tag now restricts creation, update and deletion, bypassed only by
  repository admins. A `tag` release creates the tag with the App's token, which GitHub cannot tell
  from the sandbox's, so there creation stays open (moving and deleting do not); the same trade as
  promote releases. The preflight counts only active tag rulesets that cover every tag (`~ALL`):
  Taskpod cannot know which tag patterns a repository's workflows react to.
- **Squid allowlist without reverse DNS.** `dstdomain` matched a `CONNECT <ip>:443` by the IP's
  reverse DNS, which the owner of that IP controls (a PTR record of `api.anthropic.com` was
  enough to get out). The ACL now uses `-n`, and CONNECTs to IP literals are refused before the
  allowlist is consulted.

## GitHub App created on the admin page (2026-12-04)

- **One App per installation, created with GitHub's manifest flow.** A shared public App would give
  its key holder write access to every installation's repositories. The manifest flow makes "your
  own App" two clicks: the admin confirms on GitHub, which hands the key to Taskpod directly.
- **The key is stored in Postgres, encrypted with the master key** (vault, fixed associated data),
  not in a Kubernetes Secret: no new RBAC for the orchestrator. Helm values win, so GitOps setups
  keep using `git.githubApp`.
- **Workflows: write is opt-in.** With it a sandbox could push a workflow to a `claude/**` branch
  that runs with the repository's Actions secrets.
- **Without an App Taskpod still starts**: tasks and scoping chats are refused (`no_github_app`),
  the banner and the preflight (`github_app`) name the fix. Other processes pick up a newly stored
  App within 10 seconds.

## Inbox as the home page (2026-12-13)

- **Home sorts tasks by what the person has to do, not by status.** Three directions were drawn
  (guided form, action inbox, keyboard first); the action inbox was chosen. Each card carries one
  action, and a failure says in a sentence what went wrong and offers the fix, with the reason code
  kept below it for people who know them.
- **Failures leave the inbox after 7 days** (so do merged, closed and cancelled tasks). **All tasks**
  keeps the full history with the old filters. (There was no "dismiss" at first; see below.)
- **The form moved to its own page** (`/tasks/new`), opened from an *Ask Claude to…* field in the
  header. The title may stay empty and becomes the first line of the text, so a one-line request
  needs no second field.
- **The menu shrank to Inbox, All tasks, Team, Settings.** My token, Notifications, Templates,
  Scoping chats, Admin and Releases keep their URLs and are reached from Settings.
- **This is the first slice.** The task page as a timeline, a real Settings hub, the team page as
  "what's blocking the team" and an admin inbox follow in later pull requests.

## A stopped task says what it needs (2026-12-20)

- **Its own sign.** Stopped had the failure's X in another color, so a list of handed-over tasks read
  as a list of failures. It is a stop square now.
- **One line from the agent, not a guess from its report.** Stop reports run to many paragraphs. The
  agent names the decision, the missing tool or the open problem in one line for the inbox.

## Dismissing failed tasks, and no silent loss of work (2026-12-15)

- **Failed tasks can be dismissed.** Letting them drop off after 7 days left the list full of red
  tasks nobody could clear, which hid the few that mattered. A dismissal is a timestamp next to the
  `failed` status, not a new status: statistics stay true and it can be undone.
- **Several at once by picking, not "dismiss all".** On the installation this came from, 3 of 20
  failed tasks held finished work that was nowhere else.
- **A failed task's branch with unmerged commits is never deleted on its own.** The 7-day cleanup
  had deleted one such branch. Such tasks stay in the inbox until someone continues or dismisses them.
- **A continued wavework run that stops with every bead of its epic closed counts as finished.** It
  ends with `no_changes`, for which the orchestrator opens the pull request of the earlier attempts'
  commits; the agent's summary says what it could not check. A stop with open beads stays `stopped`.
  Beads committed by earlier attempts are now closed oldest first: `bd` refuses to close a bead whose
  dependency is open, so newest first left most of them open.
- **The agent is told that `origin` is a local copy.** In a continued run its base branch starts from
  the task's branch, so agents reported their own unmerged commits as "already on dev".

## Draft pull requests for work that stopped at its final checks (2026-12-20)

- **Finished work is not a failed task.** In two weeks 17 of 33 stopped runs had committed all of their
  work and stopped at the last test run, mostly on flaky tests or tools the sandbox cannot run. The
  pull requests later opened for them by hand passed CI. Three were real regressions, so it is a draft.
- **The runner decides, by beads.** `implemented` is a field next to `stopped`, not a new result code: an
  older orchestrator ignores it and behaves as before.
- **This replaces `no_changes` for a continued run that stops with every bead closed.** Its pull request
  was an ordinary one before, although the checks had not passed then either.
- **An epic's own session that stops is a stop, also after its sub-epics were pushed (2026-12-21).** The
  runner only looked at whether the local origin had moved, so sub-epics or outside blockers pushed
  before made the run `ok`, with an ordinary pull request that lacked the epic's own tasks. It now
  compares the origin before and after that session. A session that pushed but left the epic open in
  beads stays `ok`: the code is there, only the bookkeeping is not.

## Access: logins, disabled users, shutdown (2026-12-23)

- **Wrong passwords are slowed down, not locked.** After 10 in a row, one attempt per 30 seconds. The
  count is per user name, but separate for browsers the user logged in with before (signed device
  cookie, 180 days), which also have places of their own in the argon2 queue. A lock per name alone
  would let anyone lock a user out. Limits per client
  address belong on the ingress, which sees the address. Counters are in memory (one replica); a restart clears them.
- **Disabling keeps queued work.** A disabled user's queued tasks and chats stay queued and start after
  enabling, so a mistake costs nothing. Runs under way are not killed. API tokens are deleted, not
  suspended. A merge that needs a fix run on a disabled user's Claude account fails with that reason.
- **Nobody can disable themselves**, so one enabled admin always remains; the two rows are locked in a
  fixed order, so two admins cannot disable each other at once.
- **API tokens cannot manage users** or start the GitHub App setup. Merges, releases and the preflight
  still accept them.
- **Nobody becomes admin by logging in first after a switch to OIDC.** The install has data and an
  admin already, and who comes first is chance. The operator runs `taskpod set-admin`.
- **A changed generated `admin` password** ends its sessions, deletes its API tokens and enables the
  account again: whoever can change the Secret is the operator.
- **Extra Claude accounts need the main token when a run starts, too.** Deleting the main token stops
  new runs; the extra accounts are kept and shown.
- **Shutdown order.** Open logs end at once, other responses get 5 seconds, then the worker finishes
  the step it is in (at most 20 seconds). Together that fits the 30-second grace period of the pod.
- **Session cookies may be up to 60 seconds from the future**, since clocks step back; the signature
  still proves that Taskpod made them.

## GitHub: merges, revisions and tokens (2026-12-23)

- **GitHub is asked between transactions, not inside them.** A request checks the user, asks GitHub, then checks again in the transaction that writes. The reconcile loop and creating a release keep their one connection: their locks guard against a concurrent withdrawal or a second release.
- **A merge is for a commit.** The merge form sends the commit the task pushed last; another head answers 409 `head_moved` and must be confirmed. `head_sha` stays optional in the API so existing clients keep working.
- **Write access is asked per repository.** `author_association` says who someone is to the organization, not what they may push. It is only the fallback when GitHub does not tell the permission.
- **Only the Revise form is the submitter speaking.** Review comments, `/taskpod revise` comments and check output are quoted with their source.
- **Polling reads a PR's state each time and the rest on change**, plus every 10 minutes because finished checks do not change a PR's `updated_at`.
- **An automatic revision without changes ends `done`**: the pull request is as good as before and must stay watched. After the Revise button it is still a failure.
- **Sandbox tokens are revoked only once the pod is gone**, because a stopping runner still pushes partial work. They are kept in memory, not in the database; after a restart they expire by themselves.
- **A release without an answer keeps its history row**, marked as not confirmed, since GitHub may have done it.

## Operations: rollback, timeouts and pods that do not start (2026-12-23)

- **A newer schema is left alone.** `taskpod migrate` exits 0 when the database is at a revision its image does not
  ship, so `helm rollback` works across migrations. In return, migrations only add. Releases up to 0.2.18 lack this.
- **Liveness watches progress, not tick length.** `/healthz` fails after 30 minutes without a finished step. A tick
  over many tasks may take long; one step cannot, because every outside call has a timeout. A database or Git host
  outage does not fail it, since a restart would not help.
- **A pod never seen running is `pod_error`, not `timeout`.**
- **No Job without the proxy's address** while NetworkPolicies are on: the pod has no DNS and could only fail. The last
  known address outlives failed lookups, because a Service keeps its ClusterIP.
- **`unknown` is a preflight status of its own.** A probe that did not report says nothing about NetworkPolicy.
- **Proxy and Postgres pods carry no version label**, so a release does not restart them and cut running tasks.
- **`git.apiHost`:** `api.<name>.ghe.com` is used without a path, any other host under `/api/v3`.

## Intake, notifications, scoping chats and dashboard: robustness (2026-12-23)

- **Webhooks have their own loop.** Users choose the endpoints, so none may hold up the reconcile loop. DNS
  lookups run in their own small thread pool: the default pool also runs every Kubernetes call, and a lookup
  cannot be cancelled. The answer's body is never read.
- **An attempt is counted before it is sent.** A restart in the middle sends it again after the 2-minute lease
  (at least once, so a receiver can see an `id` twice), and a delivery can never be repeated without end.
- **Intake keys hold IDs, not names.** Repositories are renamed and Jira issues move. Old records keep their
  keys; the lookup matches them by event ID, so no data was rewritten.
- **A label that came with a Jira issue** is assumed only when the history fits: no label change, or the first
  one found the label there. Otherwise nobody is known to have asked, and nothing starts.
- **`/metrics` tells inside from outside by the request**: the public host name or `X-Forwarded-For` means a
  proxy, and then a login or API token is needed. A second port would have broken existing scrape configs.
- **Closing a busy scoping chat** only sets its status; the sweep deletes the sandbox on the next tick.
- **`tasks.pr_opened_at`** instead of deriving it from attempts: a finished run is not an opened pull request,
  and a draft comes from a stopped one. Existing rows are backfilled with the most likely run's end.

## Runner and CLI robustness (2026-12-23)

- **Git limits: a stall limit first, a total limit second.** A fixed timeout short enough to catch a silent connection would also cut a large repository on a slow link. So Git gives up when it hears less than 1 byte/s for 300 s (`TASKPOD_GIT_STALL_SECONDS`; GitHub sends keep-alives every few seconds while it works), and the total limit is 3600 s (`TASKPOD_GIT_TIMEOUT_SECONDS`), never past the deadline minus 30 s. `TASKPOD_PUSH_RETRY_SECONDS` limits the retries, not a push that is still moving.
- **Long steps run in the background with `wait`.** bash runs a trap only after the foreground command ends, which could outlast the 20 s grace period.
- **`ok` is written right after the code push.** The bead push and `factory_after_push` come later and cannot turn a delivered run into a failure.
- **Setup files are excluded one by one.** Excluding a whole new directory also hid source files the agent added there. Dependency, cache and build directories, and directories with more than 500 files, are still excluded as a whole: tools add files there later, and thousands of patterns make `git status` slow. The agent is told which.
- **Work a local-origin run did not push ends as `stopped`, not `no_changes`,** because "Stopped, work saved" is what happened. wavework counts only commits outside `.beads`: beads may rewrite its own files in a run that rightly changed nothing.
- **An epic whose tasks beads cannot list is not finished.** After 3 tries the run fails with its work saved, since closing the epic would skip its open tasks silently.
- **Git LFS and submodules are announced, not supported.** Support would need more hosts in the egress allowlist and tokens for other repositories.
- **CLI exit code 4** means `wait`, `submit --wait` or `logs -f` could not reach Taskpod for 10 minutes. 1 stays "failed or cancelled", so a script does not take an upgrade of Taskpod for a failed task.
- **The CLI replaces control characters with `?` in all readable output,** piped output included, because a saved log is usually shown in a terminal later. `login` warns about `http://` but does not refuse it: installs in a private network may use it.

## Reconcile loop: results, retries and dependents (2026-12-23)

- **Ended sandboxes are deleted after the commit, by the sweep.** The pod's termination message is the only copy of a result, so no step deletes a Job in its own transaction. `ttlSecondsAfterFinished` is a day and only matters while the orchestrator is down; the per-task Secret lives as long.
- **A Job is created once per attempt.** If it is gone, the task fails and pushed work is offered as *Continue*. No pull request is opened then: without the result, finished and unfinished work look the same.
- **Dependents follow the pull request, not the last attempt.** A failed or cancelled revision, CI fix or merge fix leaves its pull request mergeable, so tasks waiting for it go on waiting, also when the failure was dismissed. Only a closed pull request cancels them.
- **A plan-limit pause and "start after" combine.** The task waits for both.
- **Kubernetes errors.** 400, 403, 413 and 422 fail the task with the API's message; a used-up quota and everything else is retried without a limit for tasks (visible, cancellable) and for 30 minutes for chats, which cannot be cancelled.
- **Unreadable logs hold a result back for at most 5 minutes.** Losing the last log lines is better than losing the slot or the result.
- **Log times are not clamped.** Lines end at line feeds only, so the time is always the kubelet's; changing it would break the check for lines already stored.
- **Stored answers of an unexpected shape are plain text**, not an error: older clients may send any string.

## Web pages: lists, forms and pull requests (2026-12-23)

- **Open tasks are never cut off.** `GET /api/tasks` without paging keeps its shape and returns the newest 200 tasks plus every older one that is not over (unfinished, open pull request, failed with saved work). `total` appears only with `limit` or `offset`. The SQL condition (`service.unsettled_sql`) mirrors `inbox.lane`; a test compares the two.
- **One submit, one task, without a table.** A form's one-time `form_key` and the user id give the new task's id (UUIDv5), under an advisory lock. A second submit finds the task and leads to it. If title, text or repositories differ, it was a page reopened with Back, and a new task is made.
- **No `blob:` in the CSP.** The page decodes screenshots with `createImageBitmap` and previews them from `data:` URLs.
- **Closed pull requests** are not watched, so the task page has *Check again* for one that was reopened, instead of offering actions that GitHub's state refuses.
- **Unsent text** is kept in `sessionStorage` (this tab, this user) only while a form is sent, and filled in again after a login.
- **Browser tests** run only with `TASKPOD_PLAYWRIGHT` set, so the test setup needs no browser.

## Access: own password, confirming admin actions, login limits, locked packages (2026-12-23)

- **Changing one's own password keeps this session only.** Every other session ends and all API tokens are
  deleted, as after a reset by an admin: whoever knew the old password may have made tokens. The form says so.
  `admin` is refused, since the Secret would set its password back at the next restart.
- **A reset by an admin wins over a change under way.** After the old password was checked, the user's row is
  locked and the session epoch compared, so someone with a leaked password cannot overwrite the new one.
- **Admins confirm resets with their own password**, not with a code: it is meant for an unattended or stolen
  browser session. Wrong ones count as at login, per browser. OIDC admins have no password here and
  are not asked.
- **No limit per client address in Taskpod.** It often sees only the ingress address. The README shows a second
  Ingress for `/login` and `/auth` (ingress-nginx, Traefik), because annotations on the chart's own Ingress
  would also limit the live pages.
- **`orchestrator/requirements.txt` locks the image's packages with hashes**, wheels only, since building a
  package from source would fetch unlocked build tools. hatchling is locked in the same file (extra `build`) and
  the project is built without build isolation; it stays in the image, which is small and simpler than a second
  lock. The file is named `requirements.txt` because that is the only name Renovate documents for refreshing with pip-compile.
- **Renovate renews the lock as a whole once a week** instead of one pull request per package; the lower bounds in
  `pyproject.toml` stay. CI installs the lock before the test tools, which are not locked.

## Merging with a separate App, and confirming merge fixes (2026-12-23)

- **Merge App.** A second, optional GitHub App does what writes to protected refs. It has its own table (`github_merge_app`) instead of a second row in `github_app`, so an older image still starts on the new schema. Needed permissions per GitHub's docs: Contents: write for all four calls, Pull requests: read for the PR's state.
- The main App stands in where the merge App is not installed or GitHub refuses it. This cannot weaken anything: once the new rulesets are imported, GitHub refuses the main App. It is not tried after a lost answer (5xx, timeout).
- Rulesets are generated with the merge App only for repositories it is installed on; if GitHub cannot say, the download fails instead of giving the wrong file.
- The PR's state is read with the merge App: "blocked" may depend on who asks. If it says blocked, the main App's view counts too (old rulesets).
- **Merge fixes.** "Clean" is proven by comparing the commit's tree with GitHub's test merge of the same two parents. The alternative, a merge on a temporary branch, would start the repository's CI. No proof (conflicts, base moved) means an admin confirms.
- **git.requireRulesets** is off by default and tolerates open tag creation for `tag` releases, so installing the merge App before importing the rulesets stops no task.
- **taskpod-work-branches** blocks deletions only with the merge App, since Taskpod deletes finished work branches itself.

## Intake: whose words start a task (2026-12-23)

- **The labeller vouches for the text they saw.** An issue whose title or body anyone else edited at or after the label
  event starts nothing; Taskpod asks for a new label. Times have whole seconds, so an edit in the same second counts as
  later. People with write access are no exception, and an editor GitHub does not name counts as someone else.
- **One GraphQL query for text and edits.** REST does not say who edited a body. Reading both together leaves no
  gap between check and use, so the prompt takes title and body from that query, not from the issue list. It runs once
  per new label event, and only when a task would start. No answer: nothing is recorded, the next poll tries again.
- **Jira: creator, not reporter,** for issues created with the label, because the reporter is an editable field. Issues a
  bot or service desk creates get the "not linked" comment until a person labels them.
- **Jira comments only from the labeller and linked, enabled Taskpod users,** matched as the labeller is (account ID,
  or an email Jira shows). The prompt says how many others were left out, so a gap is visible.
- **A revision without changes is done, whoever started it.** The pull request is as good as before; its comment
  carries the answer. A merge fix without commits still fails, because the merge still cannot happen.
- **The same edit rule for Jira,** from the changelog. The issue is read first and its history after it, so an edit in
  between is found; the search's text is not used, as its index can lag behind. Only a complete history counts,
  otherwise the next poll tries again. For an issue created with the label, any edit by someone other than the creator counts.
- **"Revision finished, nothing to change" keeps the kind `pr_updated`,** with another text: webhook receivers know the
  existing kinds, and a new one would be dropped by those that filter.

## The time limit starts with the container (2026-12-23)

Replaces the earlier rule that image pull time counts against the limit.

- **The Job's deadline is moved, not replaced.** `activeDeadlineSeconds` counts from the Job's start, so the Job gets
  time to start + time limit at first, and the loop patches it to the time the pod waited + time limit once the
  container runs. Kubernetes still enforces the limit, also while the orchestrator is down; at worst (no patch) a hung
  run lasts longer by what is left of the time to start. The Role needs `patch` on Jobs for this.
- **The runner counts for itself.** `TASKPOD_TIME_LIMIT_SECONDS` from its own start needs no agreement with the
  orchestrator's clock. The Job's deadline still compares the node's clock with the control plane's.
- **`TASKPOD_DEADLINE` stays at Job creation + limit** for runner images that know only that. A later value could lie
  after the Job's deadline and lose their work. They stop early after a late start until they are rebuilt.
- **An annotation marks Jobs with the new counting.** Jobs from before the upgrade lack it and keep their deadline; they
  are not failed after the time to start either.
- **30 minutes to start, then `pod_error` with the pending reason.** Busy small clusters and autoscaling need more than a
  few minutes. Where pods queue longer for other tasks, raise `sandbox.startTimeoutSeconds`.
- **Chat turns get no `TASKPOD_TIME_LIMIT_SECONDS`:** they save nothing, so stopping them early would only cost time.

## The wavework runner has beads 1.4.2 (2026-12-28)

Replaces beads 1.3.4 in `taskpod-runner-wavework`.

- **A tracker migrated by beads 1.4 is unreadable for 1.3.** The 1.4 line moves the database from schema v66 to v74, one
  way. Once someone pushes a migrated tracker, 1.3.4 fails on every read: text-to-task got by with
  `--ignore-schema-skew`, but the runner's own `bd show <epic>` did not, so each task failed with "text-to-task reported
  an epic that does not exist" after the planning session was paid for.
- **1.4.2 also takes trackers that are still on v66.** `bd bootstrap` migrates its fresh clone, and the push after a
  successful run publishes the migrated tracker. From then on every other clone of that repository needs beads 1.4 too:
  `bd dolt pull` with the old version first, then the upgrade.
