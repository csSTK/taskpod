# Taskpod

Taskpod runs a Claude Code task (usually the text of a Jira ticket) against a Git repository in an
isolated sandbox pod on Kubernetes, pushes the result as a branch and opens a pull request. Each task
runs with the Claude credentials of the person who submitted it. One install serves one team.

> This tool is for one team or one person per installation.
> Each user signs in with their own Claude seat and saves only their own token.
> Sharing one token between people is not allowed.
> Offering this tool as a hosted service to third parties is prohibited by its licence and, as we understand them, by Anthropic's terms for subscription logins.

## How it works

```
 Task page / API ──> Orchestrator (FastAPI + reconcile loop, namespace taskpod-system)
                        │  creates one Job per task
                        v
                     Sandbox pod (namespace taskpod-sandbox)
                        clone ─> claude -p ─> commit ─> push work branch
                        │  HTTPS only through the egress proxy (host allowlist)
                        v
                     Orchestrator opens the pull request with its GitHub App
```

- Every task gets its own pod. The pod is deleted when the task ends.
- The output is always a pull request from a `claude/…` branch. Taskpod never pushes to the base
  branch.
- Two pipelines are built in. `plain` runs a single `claude -p` session. `wavework` runs a repo's
  own [wavework](https://github.com/csSTK/wavework) pipeline: planning, implementer sub-agents,
  reviews. Other factories can be installed as packages: a manifest of steps, and optionally a
  script ([docs/factories.md](docs/factories.md)).
- When a wavework or factory task's request is unclear, the task stops with questions. The submitter answers
  them on the task page and the task runs again.
- Before submitting, you can scope the next task in a chat with an agent that reads the
  repository (page **Scope**). It keeps a task draft up to date, and **Create task** submits it.
  You can attach or paste screenshots; the agent and the task's run see them, and they are
  deleted once the task's pull request is opened.

## Try it locally

With Docker, [kind](https://kind.sigs.k8s.io), `kubectl` and `helm` installed:

```bash
scripts/quickstart.sh --repos 'your-github-user/*'
```

It creates a local kind cluster, installs the published chart and prints the `admin` password and
what to do next: create the GitHub App from the Admin page, install it on a repository, save your
Claude token, submit a task. The Inbox shows a checklist of the steps until the first task is
submitted. `scripts/quickstart.sh --down` removes the cluster. This trial has no TLS and, unless you
add `--calico`, does not enforce the sandbox network allowlist; install as below for real use.

## Install

You need Kubernetes 1.27 or newer and Helm 3.8 or newer (Helm 4 works too). Each Taskpod
installation uses its own GitHub App; Taskpod can create it for you.

1. **Install the chart:**
   ```yaml
   # my-values.yaml
   git:
     allowedRepos: ["your-org/*"]
   ingress: {enabled: true, host: taskpod.example.com, className: nginx, tls: {secretName: taskpod-tls}}
   ```
   ```bash
   helm install taskpod oci://ghcr.io/csstk/charts/taskpod --version 0.2.21 \
     -n taskpod-system --create-namespace -f my-values.yaml
   ```
   Helm prints how to open the task page and how to read the generated `admin` password.
2. **Create the GitHub App.** Log in as `admin`, open **Admin → GitHub App** and choose *Create
   GitHub App* (for your own account, or name an organization). GitHub asks you to confirm and sends
   you back; Taskpod stores the App's private key in Postgres, encrypted with the master key. The App
   is private, has no webhook, and gets *Contents: read and write*, *Pull requests: read and write*,
   *Issues: read and write* (issue intake), *Checks: read*, *Commit statuses: read* and
   *Actions: read* (job logs for fixing failing checks). Tick *Workflows: write* only if tasks must change
   `.github/workflows`: a sandbox could then push a workflow that runs with the repository's Actions
   secrets. If you created the App on the wrong account, or deleted it on GitHub, *Replace this App* on
   the same page lets you create another.
3. **Add repositories:** install the App on them and import their rulesets. The admin page's
   **Repositories** section guides you through it (see [Adding a repository](#adding-a-repository)).

**Using an App you created yourself** (for example with GitOps, or when the master key is not kept,
see [Generated secrets](#generated-secrets-helm-template-and-gitops)): give it the permissions above
and turn off its webhook, store its key with
`kubectl -n taskpod-system create secret generic taskpod-github-app --from-file=private-key=app.pem`,
and set `git.githubApp: {appId: "123456", privateKeySecretRef: taskpod-github-app}`. These values
win over an App created on the admin page.

The App may only create and update `claude/**` branches: protect your base branches with a ruleset
that restricts every other branch. To let admins merge and release from Taskpod, let the App merge
pull requests into the base branches, update the release branches of `git.repoReleases`, and create
tags (for example as a bypass actor of those rules). The Repositories section offers these rulesets
per repository as files to import. For the `wavework` pipeline, also allow `refs/dolt/data` and the
`__dolt_remote_info__` branch (beads sync).

Install-time checks stop the install with a message that names the check and the fix. They cover
missing values, a GitHub App ID without its key Secret, a missing default StorageClass and an unknown ingress
class. A pre-install hook also checks the Kubernetes version, DNS for the Git host, and outbound
HTTPS to `api.anthropic.com`. The orchestrator then runs the full preflight, which adds sandbox
permissions, NetworkPolicy enforcement and the egress proxy. For the last two it starts a short pod in
the sandbox namespace, in the RuntimeClass tasks get; when that pod does not report, NetworkPolicy
enforcement shows as `unknown` and the check runs again twice. The results appear on the Admin page.

An ingress without `ingress.tls` is refused, because sign-in and saved tokens would cross the network
unencrypted. If TLS ends in front of the ingress (for example at a load balancer), set
`ingress.externalTls: true`; for a throwaway test setup, `ingress.allowInsecure: true`.

### Generated secrets, `helm template` and GitOps

The chart generates the master key (it encrypts users' saved tokens), the session secret, the
`admin` password and the Postgres password once, into the Secret `taskpod-generated`, and reads them
back from the cluster on every `helm upgrade`. `helm uninstall` keeps this Secret, so a reinstall
under the same release name keeps them too.

`helm template | kubectl apply`, Argo CD and other tools that render without cluster access cannot
read them back: every render would make a new master key, and all saved tokens would become
unreadable. With those tools, create the Secret yourself and set `secrets.existingSecret`:

```bash
pg="$(openssl rand -hex 24)"
kubectl -n taskpod-system create secret generic taskpod-secrets \
  --from-literal=master-key="$(openssl rand -base64 32)" \
  --from-literal=session-secret="$(openssl rand -hex 32)" \
  --from-literal=admin-password="$(openssl rand -hex 12)" \
  --from-literal=postgres-password="$pg" \
  --from-literal=database-url="postgresql+asyncpg://taskpod:$pg@taskpod-postgres:5432/taskpod"
```

`postgres-password` and `database-url` are only needed with the bundled Postgres, `admin-password`
only with `auth.mode: local`. A GitHub App created on the admin page is stored encrypted with the master
key too: if the master key is lost, create the App again or set `git.githubApp`.

### Images

The chart pulls the published images from `ghcr.io/csstk` at the chart's `appVersion`:
`taskpod-orchestrator`, `taskpod-runner` and `taskpod-runner-wavework` (amd64 and arm64). They are
public, so no pull secret is needed. To use your own build, set `image.<name>.repository` and
`tag`:

```bash
docker build -t <registry>/taskpod-orchestrator:0.2.21 orchestrator
docker build -t <registry>/taskpod-runner:0.2.21 runner
docker build -t <registry>/taskpod-runner-wavework:0.2.21 -f runner/Dockerfile.wavework \
  --build-arg BASE_IMAGE=<registry>/taskpod-runner:0.2.21 runner   # only for the wavework pipeline
```

The runner image is the sandbox. It has no language toolchains; every release also publishes
`taskpod-runner-node`, `-python`, `-jvm` and `-go` ([runner/images](runner/images/README.md)). Use
one for all tasks (`image.runner`) or per repository:

```yaml
sandbox:
  repoImages:
    your-org/web: ghcr.io/csstk/taskpod-runner-node:0.2.21
    your-org/api: ghcr.io/csstk/taskpod-runner-python:0.2.21
egress:
  extraHosts: [registry.npmjs.org, pypi.org, files.pythonhosted.org]
```

Teams can also build their own image. The contract is that the image provides `git`, `claude` and
`/entrypoint.sh` behaving like [`runner/entrypoint.sh`](runner/entrypoint.sh).

### Per-repository setup

A repository can prepare the sandbox itself with `.taskpod/setup.sh`: Taskpod runs it with `bash`
after the clone and before the agent, for example `pnpm install --frozen-lockfile` or
`uv sync`. It may take up to 15 minutes (`sandbox.setupTimeoutSeconds`). If it fails, the task
still runs and the agent is told what failed. It may leave a server running in the background. Files
it creates that Git does not ignore are kept out of the commit; new files the agent adds beside
them are committed, except in directories of dependencies, caches or build output
(`node_modules`, `.venv`, `target` and the like) and in ones with more than 500 files. Downloads go through the egress proxy, so the registries must be in
`egress.extraHosts`.

### Git LFS and submodules

Neither is supported in the sandbox. Files tracked by Git LFS are small pointer files there, and
submodule directories are empty. A task on such a repository still runs: its log starts with a
warning, and the agent is told not to change LFS files and to name what it could not build or test.

### Important values

| Value | Default | Meaning |
| --- | --- | --- |
| `auth.mode` | `local` | `local`: accounts created by an admin. `oidc`: your identity provider (`auth.oidc.*`) |
| `auth.allowedEmailDomains` | `[]` | With OIDC, only these email domains may log in |
| `modelAuth` | `subscription` | `subscription`: users save a `claude setup-token` token. `api_key`: users save an Anthropic API key |
| `git.githubApp` | empty | `appId` and `privateKeySecretRef` of an App you created yourself; empty: create it on the admin page |
| `git.mergeApp` | empty | A second App, same keys, that merges and releases instead of the first ([why](#a-separate-app-for-merging)); empty: create it on the admin page, or go without |
| `git.requireRulesets` | `false` | Start no task in a repository without the `claude/**` and tag rulesets |
| `git.allowedRepos` | required | `owner/name` patterns (`*` allowed) users may submit tasks for; a wildcard lists the matching repositories the App is installed on |
| `git.repoPipelines` | `{}` | Per repository: `"owner/name": wavework`, or a factory's name |
| `factories` | `{}` | Installed factories: image, timeout, limit, manifest ([docs/factories.md](docs/factories.md)) |
| `git.repoReleases` | `{}` | Per repository: how admins release it (`promote` or `tag`), see [Merging and releases](#merging-and-releases) |
| `sandbox.runtimeClass` | `auto` | `auto` prefers Kata, then gVisor. Also accepts a RuntimeClass name or `none` |
| `sandbox.timeoutSeconds` | `3600` | Hard limit per task (`waveworkTimeoutSeconds` for wavework), counted from the start of its container |
| `sandbox.startTimeoutSeconds` | `1800` | How long a pod may take to start (scheduling, image pull) before its task fails with the reason. Raise it when tasks queue for a busy cluster. Custom runner images built from an older release count the time limit from the Job's creation until they are rebuilt |
| `sandbox.maxParallelPerUser` | `2` | Running tasks per user (`waveworkMaxParallelPerUser`: 1) |
| `sandbox.repoImages` | `{}` | Per `"owner/name"`: the image its tasks run in, e.g. a toolchain image |
| `sandbox.env`, `sandbox.repoEnv` | `{}` | Extra environment variables for task pods, for all repositories or per `"owner/name"` (wins over `env`). Not secret. Taskpod's own names (`TASKPOD_*`, `ANTHROPIC_*`, `CLAUDE_CODE_*`, proxy variables, `HOME`, `PATH`) are rejected. See [Tests with a database](#tests-with-a-database) |
| `sandbox.planLimitMaxResumes` | `6` | How often a task that hit the Claude plan limit resumes on its own after the reset; `0` fails it at once |
| `sandbox.timeoutMaxResumes` | `1` | How often a task that hit its time limit continues on its own on the work it saved; `0` fails it at once |
| `sandbox.planLimitRetrySeconds` | `3600` | Wait before resuming when Claude Code reports no reset time |
| `egress.extraHosts` | `[]` | Extra hosts sandboxes may reach, e.g. package registries. Newer Playwright versions (seen with 1.58 and 1.65) get Chromium through a redirect to `storage.googleapis.com`; that host is shared by all Google Cloud Storage buckets, so it is not on by default |
| `intake.jira.*` | off | Jira Cloud intake: `url`, `email`, `apiTokenSecretRef`, `label` (`taskpod`), `projects` (`KEY: owner/name`) |
| `intake.github.label` | `taskpod` | Label that turns an open issue into a task; `""` turns issue intake off (`pollSeconds`: 60) |
| `notifications.allowPrivateHosts` | `false` | Let users' webhooks go to private, loopback or in-cluster addresses, and over plain `http` |
| `postgres.bundled` | `true` | Set `false` and `postgres.externalUrlSecretRef` to use your own Postgres |
| `postgres.appArmorProfile` | `""` | AppArmor profile type of the bundled Postgres. Set `Unconfined` (Kubernetes 1.30+) if the node log shows AppArmor denying `signal` for `postgres`: it then hangs in recovery |
| `postgres.storage` | `20Gi` | Size of a new volume claim. An existing claim keeps its size; grow it in place |

See [`chart/taskpod/values.yaml`](chart/taskpod/values.yaml) for all values.

## Using it

1. Log in. On first login, confirm the usage notice.
2. Under **Settings → My token**, paste a token you created on your own machine with `claude setup-token`. In
   `api_key` mode, paste an Anthropic API key instead. The token is encrypted (AES-256-GCM) before
   it is stored, and no page or API returns it.
3. Submit a task: type what should change into **Ask Claude to…** at the top of every page (or
   choose **New task**), pick a repository, and optionally give a title (default: the first line of
   the text) and a ticket key. **Talk it through first** opens a scoping chat instead.
4. The home page, **Inbox**, sorts your tasks by what you have to do: **Needs you** (questions to
   answer, tasks saved for later, and tasks that failed in the last 7 days, each with why in plain
   words and the button that fixes it, or **Dismiss** to drop it), **Working**, **Ready to review** (open pull requests) and
   **Done this week**. A task that needs you, runs, or has an open pull request stays there however old
   it is. **All tasks** lists every task with filters, 100 per page; under *Failed* you can pick
   several and dismiss them together.
5. Follow the live log. When the task is done, the pull request link appears. Every PR says that it
   was produced by an automated Claude Code session and needs human review.
6. If a task hits your Claude plan's usage limit, it pauses ("Paused: plan limit, resumes at
   HH:MM UTC") and runs again by itself after the reset. Your other queued tasks wait for the reset
   too. **Start now** runs it earlier, **Cancel task** drops it. With more than one Claude account
   (**My token**, *Claude accounts*: up to three more `claude setup-token` tokens, or
   `POST /api/me/accounts`), a run that hits the limit continues on your next account at once, and
   tasks only pause when all of them are at their limit.
7. To change the pull request of a done task you submitted, review it on GitHub as you would any PR,
   then use **Revise from review** on the task page (or `POST /api/tasks/{id}/revise`), optionally
   with extra instructions. Taskpod reads the review summaries, review comments and conversation
   comments written since the last revision, only from people with write access to the repository,
   and runs the task again on the PR's branch. The new commits update the same pull request, and
   Taskpod adds one comment with the run's summary. A merged or closed PR cannot be revised, and
   without new feedback or instructions there is nothing to revise. GitHub does not notify Taskpod,
   so Taskpod checks for that itself only if you turn on *Revise my tasks when a reviewer asks for
   it* on **My token**: then a reviewer's **Request changes**, or a comment starting with
   `/taskpod revise` (plus optional instructions), starts the revision within a minute, at most 3
   times per task, on your token. If it cannot start (for example without a saved token), the task's
   log says why. *Fix failing checks on my tasks' pull requests* does the same
   when the checks of a pull request your task pushed fail: Taskpod runs one revision per commit
   with the failed checks' output and, if the App has *Actions: read*, the end of each failed
   job's log (at most 2 per task). If a revision finds nothing to change, however it was
   started, it says so on the pull request and the task stays done.

### Two-factor authentication

With `auth.mode: local`, each user can turn on two-factor authentication (TOTP) under **My token**:
scan the QR code with an authenticator app (1Password, Bitwarden, Google Authenticator, Aegis, ...),
type the code it shows, and save the 10 recovery codes. From then on, logging in asks for a code from
the app after the password; a recovery code works once instead. Five wrong codes in a row lock the
second step for 15 minutes. The JSON login (`POST /auth/local/login`) takes the code as `totp`.
API tokens are not affected. With `auth.mode: oidc`, your identity provider handles MFA.

A user who lost both their phone and their recovery codes: another admin clicks **Reset** in the
*Two-factor* column on **Admin** and types their own password. A locked-out admin runs
`kubectl -n taskpod-system exec deploy/taskpod -c orchestrator -- taskpod reset-mfa admin`.

### Users who leave, and leaked passwords

On **Admin**, *Disable* ends a user's sessions, deletes their API tokens, blocks their login and
keeps their queued tasks from starting; a task that runs at that moment goes on until you cancel it.
With OIDC, do this too when you remove someone from the identity provider: Taskpod asks it only at
login, and an API token works without one. *New password* (local accounts) sets a password and ends
the old sessions and API tokens; the admin types their own password to confirm. Users with a local
account change their own password under **My token** (current password, new password, and a code if
two-factor authentication is on). That too ends their other sessions and deletes their API tokens. The
password of `admin` comes from the Secret `taskpod-generated`
(or your `secrets.existingSecret`): change it there and restart the orchestrator. *Clear* removes a
GitHub or Jira account that a user linked by mistake.

**Switching from local accounts to OIDC:** nobody who logs in with OIDC is admin at first. Log in
once, then make yourself (or someone else) admin with
`kubectl -n taskpod-system exec deploy/taskpod -c orchestrator -- taskpod set-admin <user id>` with
the user id (`sub`) of your provider; given an email, it prints the user ids that have it.

### Limiting login attempts per address

Taskpod slows down wrong passwords per user name, but sets no limit per client address: behind an
ingress it may see one address for everybody. If Taskpod is reachable from the internet, add a limit
at the ingress for `/login` and `/auth` (password, code and OIDC logins). `ingress.annotations` is
the wrong place for it: those annotations cover every page, and the live pages send many requests.
Create a second Ingress for the same host next to the chart's, in Taskpod's namespace. Both examples
allow 30 requests per minute and address; use your own host, class and TLS Secret.

With [ingress-nginx](https://kubernetes.github.io/ingress-nginx/user-guide/nginx-configuration/annotations/#rate-limiting)
(each controller replica counts on its own; refused requests get a 503 unless the controller's
`limit-req-status-code` says otherwise):

```yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: taskpod-login
  namespace: taskpod-system
  annotations:
    nginx.ingress.kubernetes.io/limit-rpm: "30"
    nginx.ingress.kubernetes.io/limit-burst-multiplier: "1"
spec:
  ingressClassName: nginx
  tls: [{hosts: [taskpod.example.com], secretName: taskpod-tls}]
  rules:
    - host: taskpod.example.com
      http:
        paths:
          - {path: /login, pathType: Prefix, backend: {service: {name: taskpod, port: {name: http}}}}
          - {path: /auth, pathType: Prefix, backend: {service: {name: taskpod, port: {name: http}}}}
```

With [Traefik](https://doc.traefik.io/traefik/middlewares/http/ratelimit/) (refused requests get a
429), a Middleware and an Ingress that names it as `<namespace>-<name>@kubernetescrd`:

```yaml
apiVersion: traefik.io/v1alpha1
kind: Middleware
metadata:
  name: taskpod-login
  namespace: taskpod-system
spec:
  rateLimit:
    average: 30
    period: 1m
    burst: 30
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: taskpod-login
  namespace: taskpod-system
  annotations:
    traefik.ingress.kubernetes.io/router.middlewares: taskpod-system-taskpod-login@kubernetescrd
spec:
  ingressClassName: traefik
  tls: [{hosts: [taskpod.example.com], secretName: taskpod-tls}]
  rules:
    - host: taskpod.example.com
      http:
        paths:
          - {path: /login, pathType: Prefix, backend: {service: {name: taskpod, port: {name: http}}}}
          - {path: /auth, pathType: Prefix, backend: {service: {name: taskpod, port: {name: http}}}}
```

If the chart's Ingress has other annotations that your controller needs (for example Traefik's
`router.entrypoints` or `router.tls`), repeat them here. Check first that the controller sees the
real client addresses (its access log shows them). Behind a load balancer or a NodePort that hides
them, all users share one limit: set `externalTrafficPolicy: Local` on the controller's Service or
use the PROXY protocol, or, when a proxy in front sets `X-Forwarded-For`, let the controller read the
address from there (ingress-nginx: `use-forwarded-headers`; Traefik: `sourceCriterion.ipStrategy.depth`
in the Middleware).

### Command line

The `taskpod` command submits and follows tasks from a terminal or a script. Install it with
[uv](https://docs.astral.sh/uv/) (or pipx), create an API token on **My token** and log in:

```bash
uv tool install "git+https://github.com/csSTK/taskpod@v0.2.21#subdirectory=cli"
taskpod login --url https://taskpod.example.com      # paste the API token
taskpod submit your-org/app -m "Fix the date format in the invoice PDF" --wait
taskpod list
taskpod logs 1a2b3c4d -f
```

See [cli/README.md](cli/README.md) for every command. Scripts can call the JSON API directly with
`Authorization: Bearer <token>`.

### Team dashboard

**Team** shows what Taskpod did for the team in the last 7, 30 or 90 days: tasks, pull
requests, merge rate, median time to PR and to merge, cost per repository and per week, why tasks
failed, and (for admins) per person. Merges done on GitHub are picked up within about 15 minutes.

### Templates and batches

Tasks you run often can be saved as templates: *Save as template* below the task form, then pick
them in the form's *Template* list (**Templates** lists and deletes them; admins can share one with
everyone). *Also run in other repositories* creates the same task in up to 20 repositories at once,
each with its own pull request, for example to bump a dependency everywhere.

### Tasks from GitHub issues

Add the label `taskpod` (Helm `intake.github.label`) to an open issue in an allowed repository,
and within a minute Taskpod starts a task for it: as the Taskpod user who linked your GitHub
account on **My token**, with your Claude token. The task gets the issue's title, text and the
comments of people with write access; its pull request says `Closes #<n>`. Taskpod comments on the
issue with the task link, or with what is missing (no linked account, no saved token). To run it
again, remove the label and add it again. If someone else edits the title or description after you
added the label, Taskpod starts nothing and asks you on the issue to read it and label it again.
The App needs *Issues: read and write*; an App created
before Taskpod 0.2.8 needs it added on GitHub (*Settings → Developer settings → GitHub Apps →
Permissions*) and accepted on each installation.

Jira Cloud works the same way: set `intake.jira` (site URL, the email and API token of an account
that can browse the projects and comment, and which repository each project's tasks go to):

```yaml
intake:
  jira:
    url: https://acme.atlassian.net
    email: taskpod-bot@acme.com
    apiTokenSecretRef: taskpod-jira   # kubectl create secret generic taskpod-jira --from-literal=api-token=...
    projects: {SHOP: acme/shop}
```

The task gets the last 30 comments by the person who added the label and by people who linked their
Jira account in Taskpod, and says how many others were left out. An issue created with the label
belongs to its creator, not to its reporter. As on GitHub, an edit of the summary or description by
someone else after that needs a new label.

Users link their Jira account on **My token** (paste their Jira profile URL). The task carries the
issue key as its ticket key, and the PR links the Jira issue.

### Notifications

Under **Notifications**, turn on desktop notifications for this browser, or save a webhook URL.
Taskpod then tells you when your task opened or updated its pull request, failed, stopped, needs
your answers, paused at the plan limit, or when its pull request was merged or could not be.
The webhook gets a JSON POST whose `text`/`content` line shows up as is in Slack, Mattermost and
Discord incoming webhooks; other tools read `event` and `task` (see [BUILD_SPEC.md](BUILD_SPEC.md)
§15.3). Only `https` URLs to public addresses are accepted unless an admin sets
`notifications.allowPrivateHosts` (for example for an ntfy inside your network).

### Adding a repository

The admin page's **Repositories** section lists every repository Taskpod may work on: whether the
GitHub App is installed on it, what the last preflight found about its `claude/**` ruleset, its
pipeline and release, and the rulesets to import. Its *Add a repository* guide walks through:

1. Install the GitHub App on the repository (the section links to the App's installation page).
2. With an owner wildcard in `git.allowedRepos` (`your-org/*`), that is all Taskpod needs: the
   repository shows up in the task form within a minute. Exact entries need a `helm upgrade`.
   `git.allowedRepos` stays the boundary: Taskpod never works on a repository outside it, even if
   the App is installed there (the section names such repositories).
3. Import the repository's `taskpod-sandbox` ruleset on GitHub (*Settings → Rules → Rulesets → New
   ruleset → Import a ruleset*): every branch outside `claude/**` restricts creations, updates,
   deletions and force pushes; repository admins can always bypass it, the Taskpod App only to merge
   pull requests. Import `taskpod-tags` too: tasks cannot create, move or delete tags, which could
   start a release workflow (only repository admins bypass it; with a `tag` release, creating tags
   stays open because the App creates the release tag). A `promote` release adds `taskpod-release`, which lets the App fast-forward the
   release branch; that branch is then open to the sandbox token too, the price of one-click
   promote. Add bots that push branches (Renovate, Dependabot) as bypass actors after the import.
4. Run the preflight: the repository's ruleset turns `pass` (it checks branches and tags).

`taskpod-work-branches` is an optional extra: it blocks force pushes on `claude/**`, so a task cannot
rewrite another task's branch (it can still add commits). Taskpod deletes finished work branches
itself, so the file blocks deletions only where a [merge App](#a-separate-app-for-merging) is
installed, which then does the cleanup.

With `git.requireRulesets: true` no task starts in a repository without the `claude/**` and tag
rulesets; it fails with a message that names what is missing. Import them everywhere first.

### Merging and releases

Admins can finish the work from Taskpod:

- **Merge pull request** on a done task's page merges its PR with a merge commit once GitHub
  reports it mergeable and its checks passed. Failing checks or required reviews stop the merge
  with a message. If someone pushed to the PR after the commit the page shows, nothing is merged
  until you confirm the new commit. If the PR conflicts with its base branch, or is behind a base branch that must
  be up to date, one more attempt first merges the base branch into the PR branch (no rebase:
  Taskpod never force-pushes). Claude Code resolves the conflicts on the submitter's Claude seat,
  then Taskpod waits for the checks again and merges. The work branch is deleted afterwards.
- **Releases** lists the repositories in `git.repoReleases`, the commits not yet released, and
  releases them with one button:
  ```yaml
  git:
    repoReleases:
      your-org/app: {type: promote, from: dev, to: prd}  # fast-forward prd to dev
      your-org/lib: {type: tag, branch: main}            # tag main + GitHub release with notes
  ```
  The push to the release branch or the new tag starts your repository's own release workflow.

After such an extra attempt Taskpod reads the pull request's new head from GitHub. It goes on by
itself only when that commit is exactly the approved one plus the base branch, with the same content
as GitHub's own test merge. When conflicts were resolved (or the base moved in between), the merge
stops with a link to the changes, and one click merges the new head once you have looked at it.

### A separate App for merging

Optional. GitHub cannot tell the App token in a sandbox from the orchestrator's token of the same
App. So as long as one App does everything, a rule that lets Taskpod merge pull requests also lets
the code in a sandbox do it, and a `promote` or `tag` release leaves the release branch or tag
creation open to tasks. With a second App, the *merge App*, the rulesets let only that one through.
It merges, promotes, releases and deletes finished work branches; its token never leaves the
orchestrator. In this order:

1. **Create it:** *Admin → Merge App → Create merge App*, for the account that owns the
   repositories. It gets *Contents: read and write* and *Pull requests: read*; tick *Workflows* if
   pull requests or releases can change `.github/workflows`. Or create it yourself, store its key
   like the first App's (`--from-file=private-key=merge-app.pem`) and set
   `git.mergeApp: {appId: "234567", privateKeySecretRef: taskpod-merge-app}`.
2. **Install it** on the repositories. Where it is missing, the main App goes on merging, and the
   admin page, the task log and the Releases page say so.
3. **Import the rulesets again**, only after step 2: download each repository's files from
   *Admin → Repositories*, delete the old rulesets of the same names on GitHub and import the new
   ones. Until then the main App steps in when GitHub refuses the merge App.
4. **Run the preflight.** The Repositories table names the repositories that lack the merge App or
   whose rulesets still let the main App through.

Before you remove the merge App or uninstall it from a repository, remember that its rulesets let
only that App through: import the repository's rulesets once more afterwards.

The same functions are available as a JSON API (`/api/...`, session cookie plus `X-CSRF-Token`
header). See [BUILD_SPEC.md](BUILD_SPEC.md) §8.

### Tests with a database

Sandboxes have no Docker, so Testcontainers and `docker compose` cannot start a database there.
Instead the runner image starts a throwaway PostgreSQL 16 with PostGIS in every task pod (not for
scoping chats), on `127.0.0.1:5432` only, and sets:

| Variable | Value |
| --- | --- |
| `TASKPOD_POSTGRES_URL` | `postgresql://taskpod@127.0.0.1:5432/postgres` |
| `TASKPOD_POSTGRES_JDBC_URL` | `jdbc:postgresql://127.0.0.1:5432/postgres?user=taskpod` |
| `DATABASE_URL` | same as `TASKPOD_POSTGRES_URL`, unless `sandbox.env` / `sandbox.repoEnv` set it |
| `PGHOST`, `PGPORT`, `PGUSER`, `PGDATABASE` | `127.0.0.1`, `5432`, `taskpod`, `postgres` (same rule) |

User `taskpod` is a superuser with trust authentication: no password is needed, and any password is
accepted. Tests may create and drop databases. The data lives in the pod's `/work` and counts
against its ephemeral-storage limit (10Gi by default); the server runs with test settings (no
fsync, small WAL, at most 2 GB of temporary files per query), see [DECISIONS.md](DECISIONS.md). The
agent is told all of this, and not to try Docker.

Kubernetes evicts a pod over that limit within seconds, too fast to save anything. So while the
agent runs, the runner measures what the sandbox has written (`/work`, `$HOME`, `/tmp`) once a
minute, logs it at every 10% step above 50%, and at 85% stops the agent and saves its work like at
the time limit: the task fails with `disk_limit` and can be continued after raising
`sandbox.resources.limits.ephemeral-storage`.

Testcontainers itself has no setting to use an existing database instead of a container (checked
for Java and Python), so **the project's test setup has to choose**. Taskpod does not change it.
Typical switches, keyed on `TASKPOD_POSTGRES_URL` (or a variable you set with `sandbox.repoEnv`):

- **Spring Boot with `@ServiceConnection`**: the container's connection details win over
  `spring.datasource.*`, so the container bean must not exist in the sandbox, e.g. mark the
  container `@Bean` with `@Profile("!taskpod")`, and add `application-taskpod.properties` with
  `spring.datasource.url=${TASKPOD_POSTGRES_JDBC_URL}` and `spring.datasource.username=taskpod`.
  Then set `sandbox.repoEnv: {"owner/name": {SPRING_PROFILES_ACTIVE: taskpod}}`.
  Tests that create a `PostgreSQLContainer` directly need the same kind of branch.
- **JUnit 5**: `@Testcontainers(disabledWithoutDocker = true)` skips (instead of failing) tests that
  really need Docker, e.g. tests of Docker integrations.
- **Python (pytest)**: in the fixture that starts `PostgresContainer`, yield
  `os.environ["TASKPOD_POSTGRES_URL"]` (adapted to the driver, e.g. `postgresql+asyncpg://...`) when
  it is set, and create a fresh database per session. pytest-postgresql's `postgresql_noproc`
  fixture does the same for an existing server.
- **Anything reading `DATABASE_URL`** works as is.

For a Java build, the image needs a JDK and Maven or Gradle (a custom image), and
`repo.maven.apache.org` (or your repository) in `egress.extraHosts`. Maven and Gradle ignore
`HTTPS_PROXY`, so the runner writes the egress proxy into `~/.m2/settings.xml` and
`~/.gradle/gradle.properties` when the image has none.

## Security

- **One pod per task.** Each pod runs as a non-root user with all capabilities dropped. The sandbox
  namespace enforces the `restricted` Pod Security Standard.
- **Isolation.** Taskpod uses Kata Containers or gVisor when a RuntimeClass for them exists. Without
  one, sandboxes share the node kernel, and the task page says so.
- **Network.** Sandboxes can reach only the egress proxy (no DNS: the proxy's address is injected as a `hostAliases` entry, so DNS cannot be used to smuggle data out). The proxy allows HTTPS `CONNECT` to
  `api.anthropic.com`, `platform.claude.com`, the Git host and its API host, plus
  `egress.extraHosts`, and nothing else. This needs a network plugin that enforces NetworkPolicy;
  preflight checks it.
- **Git access.** Every task gets a GitHub App installation token that is limited to its one
  repository and to `contents: write`. It is refreshed while the task runs and revoked when the
  sandbox is gone. Only the orchestrator
  holds the right to open pull requests.

### Known limitation

The agent inside the sandbox can read its own environment and mounted secrets. That means it can see
the submitting user's Claude token and the Git token while the task runs. An agent that follows
injected instructions (from an issue, a file in the repository, a web page it fetched) can send
them out.

- **The egress allowlist does not stop this.** The allowed hosts accept data from anyone: the agent
  can, for example, create a gist or an issue on `api.github.com` with an attacker's own GitHub
  token, or write the secret into a commit or pull request on the task's branch. Treat the user's
  Claude token as readable by anyone who can put text in front of the agent. A leaked subscription
  token stays valid until it is revoked, long after the pod is gone; if a task behaved
  suspiciously, the user should revoke the token and save a new one.
- **The Git token is narrower:** one repository, `contents: write` only, refreshed only while the
  task runs, revoked afterwards (at the latest it expires within an hour), and limited by the `claude/**` ruleset.
- **Your repository's CI is outside the sandbox.** A push to `claude/**` or its pull request starts
  the repository's own workflows. They run the branch's code (tests, package scripts, Makefiles) on
  GitHub's runners, where the egress allowlist does not apply, with whatever secrets those jobs get. This holds
  without the App's Workflows permission too. For such branches, keep CI free of secrets and give
  its `GITHUB_TOKEN` read-only permissions; put jobs that need secrets behind an
  [environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
  with required reviewers, or run them only on your base branches (`on.push.branches`).
- Only let Taskpod work on repositories, issues and inputs whose authors you trust as much as the
  people who submit tasks.

The `wavework` pipeline pushes from inside the agent container, so the Git token is always present
there.

## Operations

- **Metrics:** `/metrics` (Prometheus) serves tasks by status, queue length, failures by reason, and
  task duration. Scrape the Service inside the cluster (`http://taskpod.<namespace>:8080/metrics`);
  there it needs no login. Through the Ingress it needs an API token
  (`Authorization: Bearer tp_...`).
- **Logs:** structured JSON on stdout. Audit lines carry `"audit": true`; they record task
  submissions, tokens saved or deleted, cancels, user creation, failed logins, disabled users, password
  changes and resets, and two-factor changes (turned on or off, recovery codes used or renewed, lockouts).
- **Cleanup:** the reconcile loop removes Jobs and per-task Secrets that no running task owns. It
  cancels tasks that have waited longer than `sandbox.needsInputDays` for answers. It deletes the work
  branches of cancelled, dismissed or failed tasks without a PR after `sandbox.branchRetentionDays`,
  but keeps a failed task's branch that has unmerged commits until you dismiss the task. It
  deletes the log lines of tasks that finished more than `sandbox.eventRetentionDays` (30) ago;
  the tasks themselves stay.
- **Upgrades:** `helm upgrade` keeps the generated master key, session secret and passwords, so saved
  tokens and sessions keep working. With GitOps, use `secrets.existingSecret` (see
  [Generated secrets](#generated-secrets-helm-template-and-gitops)). Running tasks go on during an
  upgrade. The egress proxy and Postgres restart only when an upgrade changes them (a new image, or
  another allowlist). When the proxy restarts, open connections of running tasks get two minutes to finish.
- **Rollback:** `helm rollback` works across database migrations: an older version that finds a newer
  schema leaves it as it is and starts. This needs a target version newer than 0.2.18. 0.2.18 and older stop in
  the `migrate` init container (`Can't locate revision`) when a later version has migrated the
  database; go forward to a fixed version instead, or restore a database backup from before the upgrade.
- **Health:** `/readyz` fails while Postgres cannot be reached. `/healthz` (the liveness probe) fails
  when the reconcile loop has hung for 30 minutes, so Kubernetes restarts the orchestrator.
- **Uninstall:** `helm uninstall taskpod -n taskpod-system` removes everything, including users'
  token Secrets, except the Postgres volume claim and the Secret `taskpod-generated`. To delete
  them too, run `kubectl -n taskpod-system delete pvc -l app.kubernetes.io/component=postgres` and
  `kubectl -n taskpod-system delete secret taskpod-generated`.
  If the install itself failed in its pre-install check (status `failed`), nothing ran yet and the
  cleanup hook has no service account to run with: remove the release with
  `helm uninstall taskpod -n taskpod-system --no-hooks`, then delete the leftover Jobs
  `taskpod-preflight` and `taskpod-uninstall-cleanup`.

## Development

```bash
uv venv -p 3.12 .venv && uv pip install --python .venv -e "orchestrator[dev]"

# To test with the exact packages of the image, install them first:
# uv pip install --python .venv --require-hashes -r orchestrator/requirements.txt

# Orchestrator: needs a throwaway Postgres
docker run -d --rm --name taskpod-test-pg -e POSTGRES_USER=taskpod -e POSTGRES_PASSWORD=taskpod \
  -e POSTGRES_DB=taskpod -p 55432:5432 postgres:16
(cd orchestrator && TASKPOD_TEST_DATABASE_URL=postgresql+asyncpg://taskpod:taskpod@localhost:55432/taskpod \
  ../.venv/bin/pytest)

# Runner: needs Docker
docker build -t taskpod-runner:dev runner
docker build -t taskpod-runner-wavework:dev -f runner/Dockerfile.wavework runner
(cd runner && ../.venv/bin/pytest)
```

`orchestrator/requirements.txt` locks the Python packages of the orchestrator image, with hashes; CI
tests with the same ones. After changing the dependencies in `orchestrator/pyproject.toml`, run the
`uv pip compile` command at the top of that file in `orchestrator/` (add `--upgrade` to renew all
versions). Renovate renews it every week. The build backend, hatchling, is pinned in both `pyproject.toml`
files and locked with the rest.

### End-to-end on kind

You need `kind`, `kubectl`, `helm`, a test repository with the GitHub App installed, and a Claude
token. These tests run real Claude sessions on that token's plan. Keep the machine awake for the
whole run, for example with `caffeinate -i` on macOS: a sleeping laptop freezes the cluster.

```bash
export TASKPOD_E2E_REPO=owner/name TASKPOD_E2E_APP_ID=123456 \
  TASKPOD_E2E_APP_KEY_FILE=app.pem TASKPOD_E2E_CLAUDE_TOKEN_FILE=claude-token.txt \
  TASKPOD_E2E_GITHUB_TOKEN=$(gh auth token)
tests/e2e/kind-up.sh            # kind cluster plus Helm install
TASKPOD_E2E=1 caffeinate -i .venv/bin/pytest tests/e2e -v
```

[DECISIONS.md](DECISIONS.md) records the choices made where the spec was silent, and the results of
everything the spec asked to verify. [docs/install-matrix.md](docs/install-matrix.md) has the
results per cluster.

## Licence

Copyright 2026 Paul Bethge. Licensed under the [Elastic License 2.0](LICENSE). You may use, copy, modify and distribute Taskpod, but you may not
provide it to third parties as a hosted or managed service.
