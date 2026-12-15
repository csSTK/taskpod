# taskpod CLI

Submit, follow and manage [Taskpod](../README.md) tasks from a terminal or a script.

```bash
uv tool install "git+https://github.com/csSTK/taskpod@v0.2.16#subdirectory=cli"   # or: pipx install ...
```

Create an API token on Taskpod's **My token** page (*API tokens*), then:

```bash
taskpod login --url https://taskpod.example.com   # paste the token; stored in ~/.config/taskpod/config.json (0600)
echo "$TOKEN" | taskpod login --url https://taskpod.example.com --token-stdin
```

`TASKPOD_URL` and `TASKPOD_TOKEN` override the stored values (for CI jobs).

| Command | Does |
| --- | --- |
| `taskpod whoami` | Who the token belongs to |
| `taskpod repos` | Repositories you can submit tasks for |
| `taskpod submit owner/name -m "text"` | Submit a task. Text from `-m`, `-f FILE`, or stdin; title from `-t` or the first line. `-b` base branch, `-k` ticket key, `--hold` save for later, `--also REPO...` the same task in more repositories, `--template NAME` start from a template, `--wait` wait for the result, `--json` |
| `taskpod list` | Your tasks, newest first (`--status`, `-n`, `--all` for admins, `--json`) |
| `taskpod show ID` | A task's details (`--json`) |
| `taskpod logs ID` | Its log; `-f` follows until it ends |
| `taskpod wait ID` | Wait until it is done |
| `taskpod cancel`, `start`, `rerun`, `dismiss ID` | As the task page's buttons |
| `taskpod revise ID -m "..."` | Revise a done task from its PR review, with extra instructions |
| `taskpod open ID` | Open it in the browser (`--print-only`) |
| `taskpod templates` | Your and shared templates |

`ID` is a task id or its first characters (the 8 the page shows). `submit --wait` and `wait` exit
with 0 when the task is done, 1 when it failed or was cancelled, and 3 when it waits for your
answers.

```bash
git diff main | taskpod submit acme/shop -t "Review and finish this change" --wait
```
