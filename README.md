# Taskpod

Taskpod runs a Claude Code task (usually a Jira ticket) in a sandbox pod on Kubernetes, against
a Git repository, and opens a pull request with the result. Each task runs with the Claude
credentials of the user who submitted it.

> This tool is for one team or one person per installation.
> Each user signs in with their own Claude seat and saves only their own token.
> Sharing one token between people is not allowed.
> Offering this tool as a hosted service to third parties is prohibited by its licence and, as we understand them, by Anthropic's terms for subscription logins.

**Status: milestone M1** (one task in a pod, driven from the command line). The web UI, the
Helm chart and hardening follow in M2–M4. See [BUILD_SPEC.md](BUILD_SPEC.md) for the spec and
[DECISIONS.md](DECISIONS.md) for choices made during the build.

## Layout

| Path | What it is |
| --- | --- |
| `orchestrator/` | Python service: reconcile loop, token vault, GitHub App client, CLI |
| `runner/` | Sandbox image: `entrypoint.sh` clones, runs `claude -p`, commits, pushes |
| `deploy/dev/` | Plain manifests for a kind dev install (until the Helm chart in M3) |
| `tests/e2e/` | M1 acceptance tests against kind |

## Tests

```bash
uv venv -p 3.12 .venv && uv pip install --python .venv -e "orchestrator[dev]"

# Orchestrator: needs a throwaway Postgres
docker run -d --rm --name taskpod-test-pg -e POSTGRES_USER=taskpod -e POSTGRES_PASSWORD=taskpod \
  -e POSTGRES_DB=taskpod -p 55432:5432 postgres:16
cd orchestrator && TASKPOD_TEST_DATABASE_URL=postgresql+asyncpg://taskpod:taskpod@localhost:55432/taskpod \
  ../.venv/bin/pytest

# Runner: needs Docker
docker build -t taskpod-runner:dev runner
cd runner && ../.venv/bin/pytest
```

### End to end on kind

You need `kind`, `kubectl`, a test repository, a GitHub App installed on it, and a Claude token
from `claude setup-token`.

The App needs `contents: write` and `pull_requests: write`.

```bash
export TASKPOD_E2E_REPO=owner/name TASKPOD_E2E_APP_ID=123456 \
  TASKPOD_E2E_APP_KEY_FILE=app.pem TASKPOD_E2E_CLAUDE_TOKEN_FILE=claude-token.txt \
  TASKPOD_E2E_GITHUB_TOKEN=<read access to the test repo>
tests/e2e/kind-up.sh
TASKPOD_E2E=1 .venv/bin/pytest tests/e2e -v
```

Submit a task by hand:

```bash
kubectl -n taskpod-system exec deploy/taskpod -- taskpod submit \
  --repo owner/name --title "Add a line to README" --prompt "Append 'hello' to README.md" --wait
```

## Known limitation

The agent inside the sandbox can read its own environment and mounted secrets. That means it
can see the submitting user's Claude token and the Git token while the task runs. The exposure
is bounded by:

- the Git token's limits: one repository, `contents: write` only, refreshed only while the task
  runs, and a ruleset that lets the App write only to `claude/**` branches;
- the pod's lifetime;
- from M3, an egress allowlist.
