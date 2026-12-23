# Factories

A factory is a pipeline that builds a task out of several Claude Code sessions, the way
[wavework](https://github.com/csSTK/wavework) plans with `text-to-task` and implements with
`next-task`. wavework is built into Taskpod. Any other factory can be added as a **package**,
without changing Taskpod.

Taskpod does the same work for a factory as for its built-in pipelines:

- it clones the repository and runs `.taskpod/setup.sh`
- it runs the steps in the sandbox, with the egress proxy and the test database
- it handles questions to the submitter, partial work, plan-limit resumes, revisions and merge fixes
- it records usage per attempt
- it pushes the work branch and opens the pull request

The factory only says which sessions to run.

## Installing a factory

1. **Get the package into a runner image**, or give the manifest in the values:

   ```dockerfile
   FROM ghcr.io/csstk/taskpod-runner:<version>
   USER root
   COPY speckit/ /usr/local/lib/taskpod/factories/speckit/
   # Whatever the factory's skills need, e.g. Node, a CLI, or Claude Code plugins:
   USER 10001
   RUN claude plugin marketplace add some-org/some-factory && claude plugin install some-factory@some-factory
   ```

   If the factory's skills live in the repository itself (`.claude/skills`, `.claude/commands`),
   you may not need an image at all: put the manifest in the values.

2. **Declare it in the Helm values** and assign repositories:

   ```yaml
   factories:
     speckit:
       image: registry.example.com/taskpod-factory-speckit:1.0   # empty: image.runner
       description: Spec-driven development
       timeoutSeconds: 10800        # default: sandbox.timeoutSeconds
       maxParallelPerUser: 1        # default: only sandbox.maxParallelPerUser applies
       rulesetExclude: []           # branches the factory syncs itself (like wavework's beads)
       # manifest: {...}            # optional: overrides the package's factory.json
   git:
     repoPipelines:
       "acme/shop": speckit
   ```

3. **Set the factory up in the repository**, as its own documentation says (for example an
   `init` command committed to the base branch). Taskpod never runs a factory's setup itself. When
   the files named in `requires` are missing, a task fails with *Pipeline not installed*.

The Admin page lists the configured factories, their images, steps and repositories.
`sandbox.repoImages` still wins over a factory's image for a repository. Build such an image
FROM the factory's image.

The runner image ships one factory, `example` (plan, implement, review: [runner/factories/example](../runner/factories/example/factory.json)).
Enable it with `factories: {example: {}}` to try the mechanism.

## The manifest: `factory.json`

```json
{
  "name": "speckit",
  "description": "Spec-driven development",
  "git": "working-tree",
  "requires": [".specify/memory/constitution.md"],
  "steps": [
    {"id": "specify", "title": "Specify", "prompt": "/specify {task}", "model": "opus",
     "questions": true, "savePartial": false, "output": "the feature directory you created"},
    {"id": "plan", "title": "Plan", "prompt": "/plan {output:specify}", "model": "opus"},
    {"id": "implement", "title": "Implement", "prompt": "/implement", "model": "sonnet", "maxTurns": 400}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `git` | `working-tree` (default) or `local-origin`, see below |
| `requires` | Paths that must exist in the repository; otherwise *Pipeline not installed* before any session |
| `script` | Optional: a bash file in the package, see [Scripts](#scripts). Only from a package in the image, not inline |
| `steps[].id` | Lowercase letters, digits, `-`, `_`; unique. Also the step's id on the task page |
| `steps[].title` | Shown on the task page (default: the id) |
| `steps[].prompt` | The session's prompt, usually a slash command. Placeholders below |
| `steps[].model` | `--model` for the session (default: Claude Code's) |
| `steps[].maxTurns` | `--max-turns` for this session (default: `sandbox.maxTurns`) |
| `steps[].questions` | `true`: the step may stop with questions for the submitter (see below) |
| `steps[].output` | What the step reports at the end (`TASKPOD_OUTPUT <value>`), for later prompts. The run fails if it doesn't |
| `steps[].savePartial` | `false` for steps that change no files (planning): a failure there saves nothing |
| `steps[].disallowedTools` | Tools the session may not use. `AskUserQuestion` is always denied |
| `steps[].appendSystemPrompt` | Extra instructions for this session |

**Placeholders** in `prompt`:

| Placeholder | Replaced with |
| --- | --- |
| `{task}` | The task text, with the submitter's answers and revision requests |
| `{repo}` | The repository name |
| `{base_branch}` | The base branch |
| `{output:<id>}` | The output of an earlier step |

They are replaced in one pass, so braces in the task text stay as they are.

Every session also gets unattended-run instructions, the sandbox's notes (test database, setup
script) and the rules for the git mode. Taskpod pushes; the factory never opens pull requests.

### Git modes

- **`working-tree`**: the factory works in the clone, on the work branch. Whatever it commits, and
  whatever it leaves uncommitted, becomes the pull request.
- **`local-origin`**: for factories that push their finished work, as wavework does. `origin` is a
  local bare copy of the repository, so the factory can push to `origin/<base branch>` as on a
  developer's machine. Only what reaches it becomes the pull request. A run that ends with work it
  did not push there is *Stopped, work saved*, with that work on the work branch. GitHub's base branch is never
  touched.

In both modes a continued run (a revision, or continuing partial work) starts from the work
branch. When a run stops early, the working tree, the factory's own git worktrees and (in
`local-origin` mode) what it pushed are kept as partial work on the work branch.

### Questions

A step with `"questions": true` is told the `TASKPOD_QUESTIONS` format, the same one wavework's
planning uses. If the step ends with that line, the task waits for the submitter's answers. The
next attempt starts from the beginning, with the answers in `{task}`.

## Scripts

When steps in a row are not enough, the package adds `"script": "factory.sh"`. The runner
sources the script before the run. It can:

- **Add hooks to the default run.** `factory_before_steps` runs after the clone and setup,
  before the first step (for example to bootstrap a factory's database).
  `factory_after_push <commit>` runs once the code is pushed (for example to sync the factory's
  state). If it fails, only a warning is logged, and the run's result is already written: stopping
  the pod meanwhile does not fail the task.
- **Replace the run** by defining `run_factory`. It must end the run through one of the helpers
  that finish it.

Helpers:

| Helper | Does |
| --- | --- |
| `factory_clone` | Clones for the git mode, continues earlier work; sets `BASE_SHA` |
| `factory_check_requires` | Checks `requires` |
| `run_setup` | Runs `.taskpod/setup.sh`; sets `SETUP_NOTE` |
| `factory_run_step <id>` | Runs one manifest step (questions, output, partial work included) |
| `factory_run_steps` | All steps in order |
| `factory_publish` | Commits or takes the local origin's head, pushes the work branch, finishes `ok`, `no_changes` or `stopped` |
| `step <id> <title>` | Starts a step on the task page |
| `log <text>` | A log line |
| `run_claude <log> <prompt> [flags]`, `classify <log>` | A session of your own; sets `CODE` and `SUMMARY` |
| `finish <result> [commit] [summary]` | Ends the run |
| `factory_fail <result> <summary>` | Ends the run and keeps partial work once a step has changed files |

Variables: `FACTORY_NAME`, `FACTORY_DIR`, `FACTORY_MANIFEST` (JSON), `FACTORY_OUTPUTS` (JSON),
`REPO_DIR`, `WORKDIR`, `PROMPT_FILE`, `TASKPOD_REPO`, `TASKPOD_BASE_BRANCH`, `TASKPOD_WORK_BRANCH`.

```bash
# factory.sh
factory_before_steps() {
  mytool bootstrap --non-interactive || return 1
}
factory_after_push() {
  mytool sync push
}
```

## Limits

- The task page shows a factory's steps as the runner starts them. The steps that are still to
  come are only listed when the manifest is in the values. wavework's wave view is specific to
  wavework.
- A merge fix (conflicts with the base branch) always runs the plain pipeline, as for wavework.
- Removing a factory from the values fails its queued tasks with *Pipeline not installed*.
