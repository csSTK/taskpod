"""GitHub App client (BUILD_SPEC sections 10.2 and 10.4).

Sandboxes get an installation token for one repository with `contents: write` only.
The orchestrator opens PRs with its own token (`pull_requests: write`), which never
reaches a sandbox.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime
from urllib.parse import quote

import httpx
import jwt

from taskpod.git.base import (INTAKE_MARKER, REVISION_MARKER, AppInfo, AppNotInstalled, CheckFailure, CheckStatus,
                              Commit, Comparison, Feedback, GitHostError, GitHostRateLimited, GitHostUnavailable, Issue,
                              IssueText, LabelEvent, MergeRefused, PullRequestSpec, PullRequestState, PushRules, Release, RulesetAccess,
                              valid_ref_name)

log = logging.getLogger("taskpod.github")

# Only feedback from people with write access to the repository reaches the agent: on a public
# repository anyone can comment, and the run uses the submitter's Claude seat and push token.
# GitHub is asked for each author's permission (`maintain` reads as `write`, `triage` as `read`).
WRITE_PERMISSIONS = ("admin", "write")
# Used only when GitHub does not tell the permission. A member or collaborator may have less than
# write access, so this is the weaker check.
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")
PERMISSION_SECONDS = 600  # how long an author's permission is reused
MAX_PERMISSION_LOOKUPS = 50  # per read; past that, authors GitHub does not call members are left out
# GitHub's tokens last an hour. The orchestrator reuses its own for this long; tokens for sandboxes
# are never shared or reused.
TOKEN_SECONDS = 45 * 60
INSTALLATION_SECONDS = 300  # how long an installation's id and permissions are reused
MAX_PAGES = 10
# Check runs and commit statuses are read up to this many pages of 100; past that the rest count
# as pending, so a merge never goes ahead on checks Taskpod did not see.
MAX_CHECK_PAGES = 10
TOO_MANY_CHECKS = "(more checks than Taskpod reads)"
# Branch names the ruleset check asks GitHub about; they never need to exist.
RULES_PROBE_BRANCH = "taskpod-ruleset-check"
RULES_PROBE_WORK_BRANCH = "claude/taskpod-ruleset-check"
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Check run conclusions that count as passed; anything else that is completed failed.
PASSED_CONCLUSIONS = ("success", "neutral", "skipped")
# Not a verdict on the code: a newer run or a person stopped it, or GitHub gave up on it.
CANCELLED_CONCLUSIONS = ("cancelled", "stale")
CHECK_OUTPUT_CHARS = 6_000
LOG_TAIL_LINES = 150
LOG_TAIL_BYTES = 200_000
# The code under test decides how long a job log is: stop reading one past these.
LOG_MAX_BYTES = 100_000_000
LOG_SECONDS = 60
_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z ")
# A push that changes .github/workflows needs this App permission on top of Contents.
# Tokens that write commits ask for it whenever the installation has it (WORKFLOWS_IF_GRANTED).
WORKFLOWS_IF_GRANTED = {"workflows": "write"}
WORKFLOWS_HINT = (" If the change touches .github/workflows, the GitHub App also needs the "
                  "Workflows: read and write permission.")


def api_base_for(host: str, api_host: str = "") -> str:
    """The REST API's base URL. `api_host` (git.apiHost) is for an API on another host than the
    Git host. GitHub Enterprise Cloud (`<name>.ghe.com`) serves it at `api.<name>.ghe.com` without
    a path; GitHub Enterprise Server under `/api/v3`."""
    if host == "github.com":
        return "https://api.github.com"
    api_host = api_host or host
    if api_host.startswith("api.") and api_host.endswith(".ghe.com"):
        return f"https://{api_host}"
    return f"https://{api_host}/api/v3"


def _check_repo(repo: str) -> None:
    """owner/name only: no `.` or `..` part that would move an API path to another endpoint."""
    if not _REPO.match(repo or "") or any(part in (".", "..") for part in repo.split("/")):
        raise GitHostError(f"not a repository name: {repo!r}")


def _ref(ref: str) -> str:
    """A branch or tag name for an API URL path: a valid Git ref name, percent-encoded except '/'.
    Raises GitHostError for anything else, so a ref cannot reach another API endpoint."""
    if not valid_ref_name(ref):
        raise GitHostError(f"not a valid branch or tag name: {ref!r}")
    return quote(ref, safe="/")


def _rate_limited(resp: httpx.Response) -> bool:
    """GitHub answers both of its rate limits with 429 or 403; a plain 403 is a missing permission."""
    return resp.status_code == 429 or resp.status_code == 403 and (
        resp.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in resp.headers
        or "rate limit" in _message(resp).lower())


def _retry_after(resp: httpx.Response) -> float:
    """Seconds until a rate limit ends, as GitHub reports it: 1 minute to 1 hour, 1 minute if unknown."""
    headers = resp.headers
    seconds = 60.0
    try:
        if "retry-after" in headers:
            seconds = float(headers["retry-after"])
        elif headers.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in headers:
            seconds = float(headers["x-ratelimit-reset"]) - time.time()
    except ValueError:
        pass
    return min(3600.0, max(60.0, seconds))


# Everything in one query, so that no edit falls between reading the text and reading its edits. The
# newest renames: they are listed oldest first.
_ISSUE_TEXT = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      title body lastEditedAt
      editor { __typename login }
      userContentEdits(first: 100) { pageInfo { hasNextPage } nodes { editedAt editor { __typename login } } }
      timelineItems(last: 100, itemTypes: [RENAMED_TITLE_EVENT]) {
        pageInfo { hasPreviousPage }
        nodes { ... on RenamedTitleEvent { createdAt actor { __typename login } } }
      }
    }
  }
}"""


def _editors(issue: dict, since: datetime) -> frozenset[str]:
    """Who edited the body or title at or after `since`: logins, "" for someone GitHub does not name."""
    def login(actor: dict | None) -> str:
        name = str((actor or {}).get("login") or "")
        # As REST writes it, so that an App is never taken for the user of the same name.
        return f"{name}[bot]" if name and (actor or {}).get("__typename") == "Bot" else name

    body, titles = issue["userContentEdits"], issue["timelineItems"]
    edits = [(datetime.fromisoformat(e["editedAt"]), login(e.get("editor"))) for e in body["nodes"] if e]
    renames = [(datetime.fromisoformat(e["createdAt"]), login(e.get("actor"))) for e in titles["nodes"] if e]
    if issue.get("lastEditedAt"):
        last = datetime.fromisoformat(issue["lastEditedAt"])
        edits.append((last, login(issue.get("editor"))))
        if body["pageInfo"]["hasNextPage"] or None in body["nodes"]:  # not all of the edits are here
            edits.append((last, ""))
    if titles["pageInfo"]["hasPreviousPage"] and (not renames or min(renames)[0] >= since):
        renames.append((since, ""))
    return frozenset(who for at, who in edits + renames if at >= since)


class GitHubApp:
    def __init__(self, app_id: str, private_key: str, host: str = "github.com",
                 client: httpx.AsyncClient | None = None, api_host: str = ""):
        self._app_id = app_id
        self._private_key = private_key
        self._client = client or httpx.AsyncClient(
            base_url=api_base_for(host, api_host),
            timeout=30,
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )
        # Caches, to stay within GitHub's rate limits; each entry starts with its end (monotonic).
        self._installations: dict[str, tuple[float, int, dict]] = {}  # repo -> id, permissions
        self._tokens: dict[tuple, tuple[float, str]] = {}  # (installation, repo, permissions) -> token
        self._permissions: dict[tuple[str, str], tuple[float, bool | None]] = {}  # (repo, login) -> can write
        self._issue_lists: dict[tuple[str, str], tuple[str, list[Issue]]] = {}  # (repo, label) -> ETag, issues

    def _app_jwt(self) -> str:
        issued = int(time.time()) - 60
        payload = {"iat": issued, "exp": issued + 540, "iss": self._app_id}
        return jwt.encode(payload, self._private_key, algorithm="RS256")

    async def _request(self, method: str, url: str, token: str, headers: dict | None = None,
                       **kwargs) -> httpx.Response:
        try:
            resp = await self._client.request(
                method, url, headers={**(headers or {}), "Authorization": f"Bearer {token}"}, **kwargs
            )
        except httpx.HTTPError as exc:
            raise GitHostUnavailable(f"{method} {url}: {type(exc).__name__}") from exc
        if resp.status_code >= 500 or _rate_limited(resp):
            problem = f"{method} {url} (HTTP {resp.status_code}) {_message(resp)}".strip()
            if resp.status_code < 500:
                raise GitHostRateLimited(problem, _retry_after(resp))
            raise GitHostUnavailable(problem)
        if resp.status_code == 401:  # e.g. the App was removed: ask for a new token next time
            self._tokens = {k: v for k, v in self._tokens.items() if v[1] != token}
        return resp

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _installation(self, repo: str) -> tuple[int, dict]:
        """The id and permissions of the App's installation on `repo` (cached)."""
        found = self._installations.get(repo.lower())
        if found is None or found[0] <= time.monotonic():
            resp = await self._request("GET", f"/repos/{repo}/installation", self._app_jwt())
            if resp.status_code == 404:
                raise AppNotInstalled(f"GitHub App is not installed on {repo}")
            if resp.status_code != 200:
                # 401 here usually means the App JWT was rejected, e.g. a clock off by minutes.
                raise GitHostError(
                    f"GitHub rejected the App for {repo} (HTTP {resp.status_code}) {_message(resp)}".strip())
            if resp.json().get("suspended_at"):  # GitHub gives no token for it
                raise AppNotInstalled(f"the GitHub App's installation on {repo} is suspended")
            found = (time.monotonic() + INSTALLATION_SECONDS, resp.json()["id"], resp.json().get("permissions") or {})
            self._installations[repo.lower()] = found
        return found[1], found[2]

    async def _installation_token(self, repo: str, permissions: dict[str, str],
                                  if_granted: dict[str, str] | None = None, *, reuse: bool = True) -> str:
        """A token for one repository with `permissions`, plus those of `if_granted` the
        installation has (GitHub refuses a token that asks for a permission it lacks). `reuse`:
        an earlier token of this kind will do; never for a token that leaves the orchestrator."""
        _check_repo(repo)
        while True:
            cached = repo.lower() in self._installations
            installation_id, granted = await self._installation(repo)
            wanted = dict(permissions)
            for name, level in (if_granted or {}).items():
                if granted.get(name) == level or (level == "read" and granted.get(name) == "write"):
                    wanted[name] = level
            key = (installation_id, repo.lower(), frozenset(wanted.items()))
            at = time.monotonic()
            if reuse and key in self._tokens and self._tokens[key][0] > at:
                return self._tokens[key][1]
            resp = await self._request(
                "POST",
                f"/app/installations/{installation_id}/access_tokens",
                self._app_jwt(),
                json={"repositories": [repo.split("/", 1)[1]], "permissions": wanted},
            )
            if resp.status_code == 201:
                token = resp.json()["token"]
                if reuse:
                    self._tokens = {k: v for k, v in self._tokens.items() if v[0] > at}
                    self._tokens[key] = (at + TOKEN_SECONDS, token)
                return token
            self._installations.pop(repo.lower(), None)
            if not cached:
                raise GitHostError(
                    f"could not mint installation token for {repo} (HTTP {resp.status_code}) {_message(resp)}".strip())
            # The App may have been installed again or lost a permission since: once more, uncached.

    async def installed_on(self, repo: str) -> bool:
        _check_repo(repo)
        try:
            await self._installation(repo)
        except AppNotInstalled:
            return False
        return True

    async def merge_app_on(self, repo: str) -> bool:
        return False  # a single App: see app_setup.AppProvider

    async def merge_app_warning(self, repo: str) -> str | None:
        return None

    async def sandbox_token(self, repo: str) -> str:
        return await self._installation_token(repo, {"contents": "write"}, WORKFLOWS_IF_GRANTED, reuse=False)

    async def read_token(self, repo: str) -> str:
        return await self._installation_token(repo, {"contents": "read"}, reuse=False)

    async def revoke_token(self, token: str) -> None:
        resp = await self._request("DELETE", "/installation/token", token)
        if resp.status_code not in (204, 401):  # 401: expired already
            raise GitHostError(f"could not revoke an installation token (HTTP {resp.status_code}) "
                               f"{_message(resp)}".strip())

    async def open_pull_request(self, pr: PullRequestSpec) -> str:
        token = await self._installation_token(
            pr.repo, {"pull_requests": "write", "contents": "read"}
        )
        owner = pr.repo.split("/", 1)[0]
        # Idempotent: a restart after creating the PR but before saving its URL finds it again.
        resp = await self._request(
            "GET", f"/repos/{pr.repo}/pulls", token,
            params={"head": f"{owner}:{pr.head}", "base": pr.base, "state": "open"},
        )
        if resp.status_code == 200 and resp.json():
            return resp.json()[0]["html_url"]

        payload = {"title": pr.title, "body": pr.body, "base": pr.base, "head": pr.head}
        resp = await self._request("POST", f"/repos/{pr.repo}/pulls", token,
                                   json={**payload, "draft": True} if pr.draft else payload)
        if pr.draft and resp.status_code == 422 and "draft" in resp.text.lower():
            # Private repositories on GitHub's free plan have no drafts: say it in the title instead.
            resp = await self._request("POST", f"/repos/{pr.repo}/pulls", token,
                                       json={**payload, "title": f"[Checks not passed] {pr.title}"})
        if resp.status_code != 201:
            raise GitHostError(f"could not open pull request (HTTP {resp.status_code}) {_message(resp)}".strip())
        return resp.json()["html_url"]

    async def pull_request_merged(self, repo: str, pr_url: str) -> bool:
        number = pr_url.rstrip("/").rsplit("/", 1)[-1]
        if not number.isdigit():
            raise GitHostError(f"not a pull request URL: {pr_url}")
        token = await self._installation_token(repo, {"pull_requests": "read"})
        resp = await self._request("GET", f"/repos/{repo}/pulls/{number}", token)
        if resp.status_code != 200:
            raise GitHostError(f"could not read pull request #{number} (HTTP {resp.status_code}) {_message(resp)}".strip())
        return bool(resp.json().get("merged"))

    async def _list(self, url: str, token: str) -> list[dict]:
        """Every item of a paginated list endpoint, up to MAX_PAGES pages of 100."""
        items: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            resp = await self._request("GET", url, token, params={"per_page": 100, "page": page})
            if resp.status_code != 200:
                raise GitHostError(f"could not read {url} (HTTP {resp.status_code}) {_message(resp)}".strip())
            batch = resp.json()
            items += batch
            if len(batch) < 100:
                break
        return items

    async def pull_request(self, repo: str, number: int) -> PullRequestState:
        token = await self._installation_token(repo, {"pull_requests": "read"})
        resp = await self._request("GET", f"/repos/{repo}/pulls/{number}", token)
        if resp.status_code != 200:
            raise GitHostError(f"could not read pull request #{number} (HTTP {resp.status_code}) "
                               f"{_message(resp)}".strip())
        data = resp.json()
        state = "merged" if data.get("merged") or data.get("merged_at") else data.get("state", "closed")
        head = data.get("head") or {}
        # A head branch in a fork can have the same name, but it is not ours.
        same_repo = str((head.get("repo") or {}).get("full_name") or repo).lower() == repo.lower()
        mergeable_state = str(data.get("mergeable_state") or "unknown")
        if data.get("mergeable") is None and mergeable_state not in ("draft",):
            mergeable_state = "unknown"  # GitHub computes it in the background after a push
        return PullRequestState(number=number, state=state, head=head.get("ref", "") if same_repo else "",
                                url=data.get("html_url", ""), head_sha=str(head.get("sha") or ""),
                                mergeable_state=mergeable_state,
                                base=str((data.get("base") or {}).get("ref") or ""),
                                merged_at=_time(data.get("merged_at")), draft=bool(data.get("draft")),
                                updated_at=_time(data.get("updated_at")),
                                merge_commit_sha=str(data.get("merge_commit_sha") or "")
                                if state == "open" and data.get("mergeable") else "")

    async def pull_request_to_merge(self, repo: str, number: int) -> PullRequestState:
        return await self.pull_request(repo, number)

    async def commit(self, repo: str, sha: str) -> Commit:
        token = await self._installation_token(repo, {"contents": "read"})
        resp = await self._request("GET", f"/repos/{repo}/git/commits/{quote(sha, safe='')}", token)
        if resp.status_code != 200:
            raise GitHostError(f"could not read commit {sha[:12]} (HTTP {resp.status_code}) {_message(resp)}".strip())
        data = resp.json()
        return Commit(sha=str(data.get("sha") or ""), tree=str((data.get("tree") or {}).get("sha") or ""),
                      parents=tuple(str(p.get("sha") or "") for p in data.get("parents") or []))

    async def pull_request_feedback(self, repo: str, number: int, since: datetime | None) -> list[Feedback]:
        token = await self._installation_token(repo, {"pull_requests": "read"})
        found: list[tuple[Feedback, str] | None] = []
        reviews = await self._list(f"/repos/{repo}/pulls/{number}/reviews", token)
        for r in reviews:
            state = str(r.get("state", "")).lower()
            body = (r.get("body") or "").strip()
            # Pending reviews are not submitted; dismissed ones were set aside by the reviewers.
            if state in ("pending", "dismissed") or (not body and state != "changes_requested"):
                continue
            found.append(_feedback(r, "review", r.get("submitted_at"), body, state=state))
        by_id = {r["id"]: r for r in reviews if r.get("id")}
        for c in await self._list(f"/repos/{repo}/pulls/{number}/comments", token):
            # A comment's created_at is when its draft was written; people see it once its review is
            # submitted, so that is its time.
            review = by_id.get(c.get("pull_request_review_id")) or {}
            if str(review.get("state", "")).lower() == "pending":
                continue
            # `position` is null once the commented line is no longer in the diff.
            outdated = c.get("position") is None and c.get("subject_type") != "file"
            found.append(_feedback(c, "review_comment", review.get("submitted_at") or c.get("created_at"),
                                   (c.get("body") or "").strip(),
                                   path=c.get("path"), line=c.get("line") or c.get("original_line"),
                                   outdated=outdated))
        for c in await self._list(f"/repos/{repo}/issues/{number}/comments", token):
            found.append(_feedback(c, "comment", c.get("created_at"), (c.get("body") or "").strip()))
        kept = [f for f in found if f is not None and (f[0].body or f[0].kind == "review")
                and (since is None or f[0].at > since)]
        return await self._by_writers(repo, kept)

    async def _can_write(self, repo: str, login: str) -> bool | None:
        """Whether `login` may push to `repo` (cached). None when GitHub does not say, e.g. because
        the installation may not read permissions."""
        key = (repo.lower(), login.lower())
        found = self._permissions.get(key)
        if found is None or found[0] <= time.monotonic():
            token = await self._installation_token(repo, {"metadata": "read"})
            resp = await self._request("GET", f"/repos/{repo}/collaborators/{quote(login, safe='')}/permission", token)
            can = resp.json().get("permission") in WRITE_PERMISSIONS if resp.status_code == 200 else None
            now = time.monotonic()
            self._permissions = {k: v for k, v in self._permissions.items() if v[0] > now}
            found = self._permissions[key] = (now + PERMISSION_SECONDS, can)
        return found[1]

    async def _by_writers(self, repo: str, items: list[tuple[Feedback, str]]) -> list[Feedback]:
        """The (feedback, author association) items whose author has write access, oldest first."""
        allowed: dict[str, bool] = {}
        for f, association in sorted(items, key=lambda i: i[1] not in TRUSTED_ASSOCIATIONS):
            if f.author in allowed:
                continue
            trusted = association in TRUSTED_ASSOCIATIONS
            # Outsiders are asked about too: GitHub reports members who hide their membership so.
            can = await self._can_write(repo, f.author) if trusted or len(allowed) < MAX_PERMISSION_LOOKUPS else False
            allowed[f.author] = trusted if can is None else can
        return sorted((f for f, _ in items if allowed[f.author]), key=lambda f: f.at)

    async def comment_on_pull_request(self, repo: str, number: int, body: str, marker: str) -> None:
        token = await self._installation_token(repo, {"pull_requests": "write"})
        url = f"/repos/{repo}/issues/{number}/comments"
        # Idempotent, like opening the PR: a restart after commenting does not comment twice.
        if any(marker in (c.get("body") or "") for c in await self._list(url, token)):
            return
        resp = await self._request("POST", url, token, json={"body": body})
        if resp.status_code != 201:
            raise GitHostError(f"could not comment on pull request #{number} (HTTP {resp.status_code}) "
                               f"{_message(resp)}".strip())

    # Issue intake (BUILD_SPEC 15.4)

    async def labeled_issues(self, repo: str, label: str) -> list[Issue]:
        token = await self._installation_token(repo, {"issues": "read"})
        found: list[Issue] = []
        # Unchanged since the last poll: GitHub answers 304, which does not count for the rate limit.
        known = self._issue_lists.pop((repo, label), None)
        for page in range(1, MAX_PAGES + 1):
            resp = await self._request("GET", f"/repos/{repo}/issues", token,
                                       headers={"If-None-Match": known[0]} if known and page == 1 else None,
                                       params={"labels": label, "state": "open", "per_page": 100, "page": page})
            if resp.status_code == 304 and known:
                self._issue_lists[(repo, label)] = known
                return list(known[1])
            if resp.status_code != 200:
                raise GitHostError(f"could not list issues of {repo} (HTTP {resp.status_code}) {_message(resp)}".strip())
            batch = resp.json()
            for i in batch:
                if not isinstance(i, dict) or i.get("pull_request"):  # the issues API lists PRs too
                    continue
                found.append(Issue(repo=repo, number=int(i["number"]), title=str(i.get("title") or ""),
                                   body=str(i.get("body") or ""), url=str(i.get("html_url") or ""),
                                   updated_at=datetime.fromisoformat(str(i["updated_at"]).replace("Z", "+00:00"))))
            if len(batch) < 100:
                if page == 1 and resp.headers.get("etag"):
                    self._issue_lists[(repo, label)] = (resp.headers["etag"], list(found))
                break
        return found

    async def label_event(self, repo: str, number: int, label: str) -> LabelEvent | None:
        token = await self._installation_token(repo, {"issues": "read"})
        latest = None
        for e in await self._list(f"/repos/{repo}/issues/{number}/events", token):
            if e.get("event") == "labeled" and str((e.get("label") or {}).get("name", "")).lower() == label.lower():
                latest = LabelEvent(id=int(e["id"]), actor=str((e.get("actor") or {}).get("login") or ""),
                                    at=datetime.fromisoformat(e["created_at"]))
        return latest

    async def _graphql(self, token: str, query: str, variables: dict) -> dict:
        """The `data` of a GraphQL query. GitHub answers errors, its rate limits too, with HTTP 200."""
        # Next to the REST API; GitHub Enterprise Server has them at /api/v3 and /api/graphql.
        url = str(self._client.base_url).rstrip("/").removesuffix("/v3") + "/graphql"
        resp = await self._request("POST", url, token, json={"query": query, "variables": variables})
        try:
            answer = resp.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            answer = {}
        errors = answer.get("errors")
        if resp.status_code == 200 and not errors and answer.get("data"):
            return answer["data"]
        first = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
        problem = str(first.get("message") or _message(resp))[:300]
        problem = f"GitHub's GraphQL API did not answer (HTTP {resp.status_code}) {problem}".strip()
        if errors and (resp.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in resp.headers
                       or first.get("type") == "RATE_LIMITED" or "rate limit" in problem.lower()):
            raise GitHostRateLimited(problem, _retry_after(resp))
        raise GitHostError(problem)

    async def issue_text(self, repo: str, number: int, since: datetime) -> IssueText:
        token = await self._installation_token(repo, {"issues": "read"})
        owner, name = repo.split("/", 1)
        data = await self._graphql(token, _ISSUE_TEXT, {"owner": owner, "name": name, "number": number})
        issue = (data.get("repository") or {}).get("issue")
        if not issue:
            raise GitHostError(f"could not read issue #{number} of {repo}")
        return IssueText(title=str(issue["title"] or ""), body=str(issue["body"] or ""),
                         editors=_editors(issue, since))

    async def issue_comments(self, repo: str, number: int) -> list[Feedback]:
        token = await self._installation_token(repo, {"issues": "read"})
        found = [_feedback(c, "comment", c.get("created_at"), (c.get("body") or "").strip())
                 for c in await self._list(f"/repos/{repo}/issues/{number}/comments", token)]
        return await self._by_writers(repo, [f for f in found if f is not None and f[0].body
                                             and INTAKE_MARKER not in f[0].body])

    async def comment_on_issue(self, repo: str, number: int, body: str, marker: str) -> bool:
        token = await self._installation_token(repo, {"issues": "read"}, {"issues": "write"})
        url = f"/repos/{repo}/issues/{number}/comments"
        if any(marker in (c.get("body") or "") for c in await self._list(url, token)):
            return True
        resp = await self._request("POST", url, token, json={"body": body})
        if resp.status_code == 403:
            return False  # the installation has Issues: read only
        if resp.status_code != 201:
            raise GitHostError(f"could not comment on issue #{number} (HTTP {resp.status_code}) {_message(resp)}".strip())
        return True

    async def default_branch(self, repo: str) -> str:
        token = await self._installation_token(repo, {"metadata": "read"})
        resp = await self._request("GET", f"/repos/{repo}", token)
        if resp.status_code != 200:
            raise GitHostError(f"could not read {repo} (HTTP {resp.status_code}) {_message(resp)}".strip())
        return str(resp.json().get("default_branch") or "main")

    async def delete_branch(self, repo: str, branch: str) -> bool:
        if not branch.startswith("claude/"):
            raise GitHostError(f"refusing to delete {branch}: not a Taskpod work branch")
        path = f"/repos/{repo}/git/refs/heads/{_ref(branch)}"
        token = await self._installation_token(repo, {"contents": "write"})
        resp = await self._request("DELETE", path, token)
        if resp.status_code == 204:
            return True
        # 422 is "Reference does not exist", or a ruleset that blocks the deletion.
        if resp.status_code == 404 or resp.status_code == 422 and "rule" not in _message(resp).lower():
            return False
        raise GitHostError(f"could not delete {branch} (HTTP {resp.status_code}) {_message(resp)}".strip())

    async def branch_exists(self, repo: str, branch: str) -> bool:
        if not valid_ref_name(branch):
            return False  # no branch can have this name
        token = await self._installation_token(repo, {"contents": "read"})
        resp = await self._request("GET", f"/repos/{repo}/git/ref/heads/{_ref(branch)}", token)
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        raise GitHostError(f"could not look up {branch} (HTTP {resp.status_code}) {_message(resp)}".strip())

    async def list_branches(self, repo: str) -> list[str]:
        token = await self._installation_token(repo, {"contents": "read"})
        return [b["name"] for b in await self._list(f"/repos/{repo}/branches", token)
                if isinstance(b, dict) and isinstance(b.get("name"), str)]

    # Merging and releasing (BUILD_SPEC 9, "Merge" and "Releases")

    async def _all_pages(self, url: str, token: str, key: str, what: str,
                         params: dict | None = None) -> tuple[list[dict], bool]:
        """Items under `key` of every page of an endpoint that answers {total_count, key: [...]}, up
        to MAX_CHECK_PAGES pages of 100. The flag is True when there were more than that."""
        items: list[dict] = []
        for page in range(1, MAX_CHECK_PAGES + 1):
            resp = await self._request("GET", url, token, params={**(params or {}), "per_page": 100, "page": page})
            if resp.status_code != 200:
                raise GitHostError(f"could not read {what} (HTTP {resp.status_code}) {_message(resp)}".strip())
            data = resp.json()
            batch = data.get(key) or []
            items += batch
            total = data.get("total_count")
            if len(batch) < 100 or (isinstance(total, int) and len(items) >= total):
                return items, False
        return items, True

    async def check_status(self, repo: str, sha: str) -> CheckStatus:
        token = await self._installation_token(repo, {"checks": "read", "statuses": "read"})
        pending: list[str] = []
        failed: list[str] = []
        commit = quote(sha, safe="")
        runs, more_runs = await self._all_pages(f"/repos/{repo}/commits/{commit}/check-runs", token, "check_runs",
                                                f"the checks of {sha[:12]}", {"filter": "latest"})
        cancelled = [str(r.get("name") or "check") for r in _cancelled(runs)]
        for run in runs:
            name = str(run.get("name") or "check")
            if run.get("status") != "completed":
                pending.append(name)
            elif run.get("conclusion") in CANCELLED_CONCLUSIONS:
                continue
            elif run.get("conclusion") not in PASSED_CONCLUSIONS:
                failed.append(name)
        statuses, more_statuses = await self._all_pages(f"/repos/{repo}/commits/{commit}/status", token, "statuses",
                                                        f"the statuses of {sha[:12]}")
        for st in statuses:
            name = str(st.get("context") or "status")
            if st.get("state") == "pending":
                pending.append(name)
            elif st.get("state") in ("failure", "error"):
                failed.append(name)
        if more_runs or more_statuses:
            pending.append(TOO_MANY_CHECKS)
        return CheckStatus(pending=tuple(sorted(set(pending))), failed=tuple(sorted(set(failed))),
                           cancelled=tuple(sorted(set(cancelled))))

    async def failed_checks(self, repo: str, sha: str) -> list[CheckFailure]:
        token = await self._installation_token(repo, {"checks": "read", "statuses": "read"}, {"actions": "read"})
        commit = quote(sha, safe="")
        runs, _ = await self._all_pages(f"/repos/{repo}/commits/{commit}/check-runs", token, "check_runs",
                                        f"the checks of {sha[:12]}", {"filter": "latest"})
        found: list[CheckFailure] = []
        for run in runs:
            if run.get("status") != "completed" or \
                    run.get("conclusion") in (*PASSED_CONCLUSIONS, *CANCELLED_CONCLUSIONS):
                continue
            out = run.get("output") or {}
            text = "\n\n".join(str(out.get(k) or "").strip() for k in ("title", "summary", "text") if out.get(k))
            annotations: list[str] = []
            if out.get("annotations_count"):
                resp = await self._request("GET", f"/repos/{repo}/check-runs/{int(run['id'])}/annotations", token,
                                           params={"per_page": 50})
                if resp.status_code == 200:
                    for a in resp.json():
                        annotations.append(f"{a.get('path')}:{a.get('start_line')}: {a.get('annotation_level')}: "
                                           f"{str(a.get('message') or '').strip()[:1000]}")
            log_tail = ""
            if (run.get("app") or {}).get("slug") == "github-actions":
                log_tail = await self._job_log_tail(repo, int(run["id"]), token)
            found.append(CheckFailure(name=str(run.get("name") or "check"), conclusion=str(run.get("conclusion")),
                                      url=str(run.get("html_url") or run.get("details_url") or ""),
                                      output=text[:CHECK_OUTPUT_CHARS], annotations=tuple(annotations),
                                      log_tail=log_tail))
        statuses, _ = await self._all_pages(f"/repos/{repo}/commits/{commit}/status", token, "statuses",
                                            f"the statuses of {sha[:12]}")
        for st in statuses:
            if st.get("state") in ("failure", "error"):
                found.append(CheckFailure(name=str(st.get("context") or "status"), conclusion=str(st.get("state")),
                                          url=str(st.get("target_url") or ""),
                                          output=str(st.get("description") or "")[:CHECK_OUTPUT_CHARS]))
        return found

    async def _job_log_tail(self, repo: str, job_id: int, token: str) -> str:
        """The last lines of an Actions job's log; "" without Actions: read or when it is gone.
        GitHub answers with a redirect to a short-lived signed URL, fetched without the token."""
        resp = await self._request("GET", f"/repos/{repo}/actions/jobs/{job_id}/logs", token, follow_redirects=False)
        location = resp.headers.get("location", "")
        if resp.status_code != 302 or not location.startswith("https://"):
            return ""
        async with httpx.AsyncClient(timeout=30) as plain:
            text = await _read_tail(plain, location)
        lines = text.splitlines()[-LOG_TAIL_LINES:]
        # Each line starts with an ISO timestamp; drop it.
        return "\n".join(_LOG_TIMESTAMP.sub("", line) for line in lines)

    async def merge_pull_request(self, repo: str, number: int, sha: str) -> str:
        # Contents: write is what GitHub asks for here, so a merge App needs no more.
        token = await self._installation_token(repo, {"contents": "write"},
                                               {"pull_requests": "write", **WORKFLOWS_IF_GRANTED})
        resp = await self._request("PUT", f"/repos/{repo}/pulls/{number}/merge", token,
                                   json={"merge_method": "merge", "sha": sha})
        if resp.status_code == 200:
            return str(resp.json().get("sha") or "")
        if resp.status_code in (405, 409):
            raise MergeRefused(f"GitHub did not merge pull request #{number} (HTTP {resp.status_code}) "
                               f"{_message(resp)}".strip())
        hint = WORKFLOWS_HINT if resp.status_code in (403, 422) else ""
        raise GitHostError(f"could not merge pull request #{number} (HTTP {resp.status_code}) "
                           f"{_message(resp)}".strip() + hint)

    async def _commit_sha(self, repo: str, ref: str, token: str) -> str:
        resp = await self._client.request(
            "GET", f"/repos/{repo}/commits/{_ref(ref)}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github.sha"})
        if resp.status_code != 200:
            raise GitHostError(f"could not resolve {ref} (HTTP {resp.status_code}) {_message(resp)}".strip())
        return resp.text.strip()

    async def compare(self, repo: str, base: str, head: str) -> Comparison:
        path = f"/repos/{repo}/compare/{_ref(base)}...{_ref(head)}"
        token = await self._installation_token(repo, {"contents": "read"})

        async def page(number: int) -> dict:
            resp = await self._request("GET", path, token, params={"per_page": 100, "page": number})
            if resp.status_code != 200:
                raise GitHostError(f"could not compare {base} with {head} (HTTP {resp.status_code}) "
                                   f"{_message(resp)}".strip())
            return resp.json()

        data = await page(1)
        listed = data.get("commits") or []
        # Oldest first: past 100 commits the newest are on the last pages.
        last = -(-int(data.get("ahead_by") or 0) // 100)
        if last > 1:
            before = listed if last == 2 else (await page(last - 1)).get("commits") or []
            listed = before + ((await page(last)).get("commits") or [])
        commits = tuple((str(c.get("sha") or ""), str((c.get("commit") or {}).get("message") or "").split("\n", 1)[0])
                        for c in listed)
        try:
            head_sha = await self._commit_sha(repo, head, token)
        except httpx.HTTPError as exc:
            raise GitHostError(f"GET {head}: {type(exc).__name__}") from exc
        return Comparison(status=str(data.get("status") or ""), ahead_by=int(data.get("ahead_by") or 0),
                          behind_by=int(data.get("behind_by") or 0), head_sha=head_sha, commits=commits)

    async def fast_forward(self, repo: str, branch: str, sha: str) -> None:
        path = f"/repos/{repo}/git/refs/heads/{_ref(branch)}"
        token = await self._installation_token(repo, {"contents": "write"}, WORKFLOWS_IF_GRANTED)
        resp = await self._request("PATCH", path, token,
                                   json={"sha": sha, "force": False})
        if resp.status_code != 200:
            hint = WORKFLOWS_HINT if resp.status_code in (403, 422) else ""
            raise GitHostError(f"could not move {branch} to {sha[:12]} (HTTP {resp.status_code}) "
                               f"{_message(resp)}".strip() + hint)

    async def latest_release(self, repo: str) -> Release | None:
        token = await self._installation_token(repo, {"contents": "read"})
        resp = await self._request("GET", f"/repos/{repo}/releases/latest", token)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise GitHostError(f"could not read the latest release (HTTP {resp.status_code}) {_message(resp)}".strip())
        data = resp.json()
        return Release(tag=str(data.get("tag_name") or ""), url=str(data.get("html_url") or ""))

    async def tag_exists(self, repo: str, tag: str) -> bool:
        path = f"/repos/{repo}/git/ref/tags/{_ref(tag)}"
        token = await self._installation_token(repo, {"contents": "read"})
        resp = await self._request("GET", path, token)
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        raise GitHostError(f"could not look up tag {tag} (HTTP {resp.status_code}) {_message(resp)}".strip())

    async def create_release(self, repo: str, tag: str, sha: str) -> str:
        _ref(tag)
        # GitHub wants Workflows too when the commit changes a workflow of the default branch.
        token = await self._installation_token(repo, {"contents": "write"}, WORKFLOWS_IF_GRANTED)
        resp = await self._request("POST", f"/repos/{repo}/releases", token, json={
            "tag_name": tag, "target_commitish": sha, "name": tag, "generate_release_notes": True})
        if resp.status_code != 201:
            raise GitHostError(f"could not create release {tag} (HTTP {resp.status_code}) {_message(resp)}".strip())
        return str(resp.json().get("html_url") or "")

    # The claude/** ruleset (README, Install step 1), checked with read-only calls

    async def _rule_types(self, repo: str, branch: str, token: str) -> frozenset[str]:
        rules = await self._list(f"/repos/{repo}/rules/branches/{_ref(branch)}", token)
        return frozenset(str(r.get("type") or "") for r in rules if isinstance(r, dict))

    async def _tag_rulesets(self, repo: str, token: str) -> list[dict]:
        """The active tag rulesets (the repository's and its owner's) that cover every tag. Rulesets limited to some tag patterns are not counted: Taskpod cannot tell
        which tags a repository's workflows react to."""
        found: list[dict] = []
        listed = await self._request("GET", f"/repos/{repo}/rulesets", token,
                                     params={"targets": "tag", "includes_parents": "true", "per_page": 100})
        if listed.status_code != 200:
            raise GitHostError(f"could not list the tag rulesets of {repo} (HTTP {listed.status_code}) "
                               f"{_message(listed)}".strip())
        for item in listed.json():
            if not isinstance(item, dict) or item.get("target") != "tag" or item.get("enforcement") != "active":
                continue
            ruleset = await self._ruleset(repo, int(item["id"]), token)
            ref_name = (ruleset.get("conditions") or {}).get("ref_name") or {}
            if "~ALL" not in (ref_name.get("include") or []) or ref_name.get("exclude"):
                continue
            found.append(ruleset)
        return found

    async def _ruleset(self, repo: str, ruleset_id: int, token: str) -> dict:
        resp = await self._request("GET", f"/repos/{repo}/rulesets/{ruleset_id}", token,
                                   params={"includes_parents": "true"})
        if resp.status_code != 200:
            raise GitHostError(f"could not read ruleset {ruleset_id} of {repo} "
                               f"(HTTP {resp.status_code}) {_message(resp)}".strip())
        return resp.json()

    async def ruleset_access(self, repo: str, branches: list[str]) -> list[RulesetAccess]:
        token = await self._installation_token(repo, {"contents": "read", "metadata": "read"})
        covers: dict[int, set[str]] = {}
        for branch in dict.fromkeys(branches):
            for rule in await self._list(f"/repos/{repo}/rules/branches/{_ref(branch)}", token):
                if isinstance(rule, dict) and rule.get("ruleset_id"):
                    covers.setdefault(int(rule["ruleset_id"]), set()).add(branch)
        found = [_ruleset_access(await self._ruleset(repo, rid, token), refs) for rid, refs in covers.items()]
        return found + [_ruleset_access(r, {"tags"}) for r in await self._tag_rulesets(repo, token)]

    async def push_rules(self, repo: str) -> PushRules:
        token = await self._installation_token(repo, {"contents": "read", "metadata": "read"})
        resp = await self._request("GET", f"/repos/{repo}", token)
        if resp.status_code != 200:
            raise GitHostError(f"could not read {repo} (HTTP {resp.status_code}) {_message(resp)}".strip())
        default = str(resp.json().get("default_branch") or "main")
        resp = await self._request("GET", f"/repos/{repo}/branches/{_ref(default)}", token)
        protected = resp.status_code == 200 and bool(resp.json().get("protected"))
        return PushRules(
            repo=repo, default_branch=default,
            default_branch_rules=await self._rule_types(repo, default, token),
            default_branch_protected=protected,
            other_branch_rules=await self._rule_types(repo, RULES_PROBE_BRANCH, token),
            work_branch_rules=await self._rule_types(repo, RULES_PROBE_WORK_BRANCH, token),
            tag_rules=frozenset().union(*map(_rule_types, await self._tag_rulesets(repo, token))),
        )

    async def app_info(self) -> AppInfo:
        resp = await self._request("GET", "/app", self._app_jwt())
        if resp.status_code != 200:
            raise GitHostError(f"could not read the GitHub App (HTTP {resp.status_code}) {_message(resp)}".strip())
        data = resp.json()
        return AppInfo(id=str(data.get("id") or self._app_id), slug=str(data.get("slug") or ""),
                       html_url=str(data.get("html_url") or ""))

    async def installed_repos(self) -> list[str]:
        app_jwt = self._app_jwt()
        found: list[str] = []
        read, failed = 0, None
        for inst in await self._list("/app/installations", app_jwt):
            if inst.get("suspended_at"):  # GitHub lists it but gives no token for it
                continue
            try:
                found += await self._repos_of(inst["id"], app_jwt)
                read += 1
            except GitHostUnavailable:
                raise  # may work in a moment; a partial list would hide repositories until then
            except GitHostError as exc:  # one broken installation must not hide the others
                log.warning("reading an installation's repositories failed",
                            extra={"installation": inst["id"], "error": str(exc)})
                failed = exc
        if failed is not None and not read:
            raise failed
        return sorted(set(found))

    async def _repos_of(self, installation_id: int, app_jwt: str) -> list[str]:
        key, at = (installation_id, "", frozenset()), time.monotonic()
        if key not in self._tokens or self._tokens[key][0] <= at:
            resp = await self._request("POST", f"/app/installations/{installation_id}/access_tokens", app_jwt,
                                       json={"permissions": {"metadata": "read"}})
            if resp.status_code != 201:
                raise GitHostError(f"could not mint an installation token (HTTP {resp.status_code}) "
                                   f"{_message(resp)}".strip())
            self._tokens[key] = (at + TOKEN_SECONDS, resp.json()["token"])
        repos, _ = await self._all_pages("/installation/repositories", self._tokens[key][1], "repositories",
                                         "the installation's repositories")
        return [str(r["full_name"]) for r in repos if isinstance(r, dict) and r.get("full_name")]


def _rule_types(ruleset: dict) -> frozenset[str]:
    return frozenset(str(r.get("type") or "") for r in ruleset.get("rules") or [] if isinstance(r, dict))


def _ruleset_access(ruleset: dict, refs: set[str]) -> RulesetAccess:
    # bypass_actors is only shown to who may edit rulesets; current_user_can_bypass is about this App.
    return RulesetAccess(name=str(ruleset.get("name") or "?"), rules=_rule_types(ruleset), refs=frozenset(refs),
                         bypass=str(ruleset.get("current_user_can_bypass") or ""))


def _time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def _cancelled(runs: list[dict]) -> list[dict]:
    """The cancelled and stale check runs, except those where another run of the same check on the
    commit ended otherwise, e.g. the run a workflow's concurrency group kept."""
    def check(run: dict) -> tuple:
        return (run.get("app") or {}).get("slug"), run.get("name")

    done = [r for r in runs if r.get("status") == "completed"]
    decided = {check(r) for r in done if r.get("conclusion") not in CANCELLED_CONCLUSIONS}
    return [r for r in done if r.get("conclusion") in CANCELLED_CONCLUSIONS and check(r) not in decided]


async def _read_tail(client: httpx.AsyncClient, url: str) -> str:
    """The last LOG_TAIL_BYTES of a text file, holding no more than that in memory; "" when it
    cannot be read. Reading stops at LOG_MAX_BYTES or LOG_SECONDS, with the tail up to there."""
    tail, size = b"", 0
    try:
        async with asyncio.timeout(LOG_SECONDS), client.stream("GET", url) as resp:
            if resp.status_code != 200:
                return ""
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                tail = (tail + chunk[-LOG_TAIL_BYTES:])[-LOG_TAIL_BYTES:]
                if size >= LOG_MAX_BYTES:
                    break
    except httpx.HTTPError:
        return ""
    except TimeoutError:
        pass
    return tail.decode("utf-8", errors="replace")


def _feedback(item: dict, kind: str, at: str | None, body: str, **extra) -> tuple[Feedback, str] | None:
    """One feedback item with its author's association to the repository, or None for Taskpod's own
    comments."""
    when = _time(at)
    if REVISION_MARKER in body or when is None:
        return None
    author = (item.get("user") or {}).get("login") or "unknown"
    return Feedback(kind=kind, author=author, body=body, at=when, **extra), str(item.get("author_association") or "")


def _message(resp: httpx.Response) -> str:
    """GitHub's error message, if the body has one. Never contains a token."""
    try:
        return str(resp.json().get("message", ""))[:300]
    except (ValueError, AttributeError):
        return ""
