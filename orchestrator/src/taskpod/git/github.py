"""GitHub App client (BUILD_SPEC sections 10.2 and 10.4).

Sandboxes get an installation token for one repository with `contents: write` only.
The orchestrator opens PRs with its own token (`pull_requests: write`), which never
reaches a sandbox.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from urllib.parse import quote

import httpx
import jwt

from taskpod.git.base import (INTAKE_MARKER, REVISION_MARKER, AppInfo, CheckFailure, CheckStatus, Comparison,
                              Feedback, GitHostError, GitHostUnavailable, Issue, LabelEvent, MergeRefused,
                              PullRequestSpec, PullRequestState, PushRules, Release, valid_ref_name)

# Only feedback from people with write access to the repository reaches the agent: on a public
# repository anyone can comment, and the run uses the submitter's Claude seat and push token.
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")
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
CHECK_OUTPUT_CHARS = 6_000
LOG_TAIL_LINES = 150
LOG_TAIL_BYTES = 200_000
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

    def _app_jwt(self) -> str:
        issued = int(time.time()) - 60
        payload = {"iat": issued, "exp": issued + 540, "iss": self._app_id}
        return jwt.encode(payload, self._private_key, algorithm="RS256")

    async def _request(self, method: str, url: str, token: str, **kwargs) -> httpx.Response:
        try:
            resp = await self._client.request(
                method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs
            )
        except httpx.HTTPError as exc:
            raise GitHostUnavailable(f"{method} {url}: {type(exc).__name__}") from exc
        if resp.status_code >= 500 or _rate_limited(resp):
            raise GitHostUnavailable(f"{method} {url} (HTTP {resp.status_code}) {_message(resp)}".strip())
        return resp

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _installation_token(self, repo: str, permissions: dict[str, str],
                                  if_granted: dict[str, str] | None = None) -> str:
        """A token for one repository with `permissions`, plus those of `if_granted` the
        installation has (GitHub refuses a token that asks for a permission it lacks)."""
        _check_repo(repo)
        app_jwt = self._app_jwt()
        resp = await self._request("GET", f"/repos/{repo}/installation", app_jwt)
        if resp.status_code == 404:
            raise GitHostError(f"GitHub App is not installed on {repo}")
        if resp.status_code != 200:
            # 401 here usually means the App JWT was rejected, e.g. a clock off by minutes.
            raise GitHostError(f"GitHub rejected the App for {repo} (HTTP {resp.status_code}) {_message(resp)}".strip())
        installation_id = resp.json()["id"]
        granted = resp.json().get("permissions") or {}
        permissions = dict(permissions)
        for name, level in (if_granted or {}).items():
            if granted.get(name) == level or (level == "read" and granted.get(name) == "write"):
                permissions[name] = level
        resp = await self._request(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            app_jwt,
            json={"repositories": [repo.split("/", 1)[1]], "permissions": permissions},
        )
        if resp.status_code != 201:
            raise GitHostError(
                f"could not mint installation token for {repo} (HTTP {resp.status_code}) {_message(resp)}".strip())
        return resp.json()["token"]

    async def sandbox_token(self, repo: str) -> str:
        return await self._installation_token(repo, {"contents": "write"}, WORKFLOWS_IF_GRANTED)

    async def read_token(self, repo: str) -> str:
        return await self._installation_token(repo, {"contents": "read"})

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
        merged_at = None
        if data.get("merged_at"):
            try:
                merged_at = datetime.fromisoformat(str(data["merged_at"]).replace("Z", "+00:00"))
            except ValueError:
                pass
        return PullRequestState(number=number, state=state, head=head.get("ref", "") if same_repo else "",
                                url=data.get("html_url", ""), head_sha=str(head.get("sha") or ""),
                                mergeable_state=mergeable_state,
                                base=str((data.get("base") or {}).get("ref") or ""), merged_at=merged_at,
                                draft=bool(data.get("draft")))

    async def pull_request_feedback(self, repo: str, number: int, since: datetime | None) -> list[Feedback]:
        token = await self._installation_token(repo, {"pull_requests": "read"})
        found: list[Feedback | None] = []
        for r in await self._list(f"/repos/{repo}/pulls/{number}/reviews", token):
            state = str(r.get("state", "")).lower()
            body = (r.get("body") or "").strip()
            # Pending reviews are not submitted; dismissed ones were set aside by the reviewers.
            if state in ("pending", "dismissed") or (not body and state != "changes_requested"):
                continue
            found.append(_feedback(r, "review", r.get("submitted_at"), body, state=state))
        for c in await self._list(f"/repos/{repo}/pulls/{number}/comments", token):
            # `position` is null once the commented line is no longer in the diff.
            outdated = c.get("position") is None and c.get("subject_type") != "file"
            found.append(_feedback(c, "review_comment", c.get("created_at"), (c.get("body") or "").strip(),
                                   path=c.get("path"), line=c.get("line") or c.get("original_line"),
                                   outdated=outdated))
        for c in await self._list(f"/repos/{repo}/issues/{number}/comments", token):
            found.append(_feedback(c, "comment", c.get("created_at"), (c.get("body") or "").strip()))
        kept = [f for f in found if f is not None and (f.body or f.kind == "review")]
        if since is not None:
            kept = [f for f in kept if f.at > since]
        return sorted(kept, key=lambda f: f.at)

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
        for page in range(1, MAX_PAGES + 1):
            resp = await self._request("GET", f"/repos/{repo}/issues", token,
                                       params={"labels": label, "state": "open", "per_page": 100, "page": page})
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
                break
        return found

    async def label_event(self, repo: str, number: int, label: str) -> LabelEvent | None:
        token = await self._installation_token(repo, {"issues": "read"})
        latest = None
        for e in await self._list(f"/repos/{repo}/issues/{number}/events", token):
            if e.get("event") == "labeled" and str((e.get("label") or {}).get("name", "")).lower() == label.lower():
                latest = LabelEvent(id=int(e["id"]), actor=str((e.get("actor") or {}).get("login") or ""))
        return latest

    async def issue_comments(self, repo: str, number: int) -> list[Feedback]:
        token = await self._installation_token(repo, {"issues": "read"})
        found = [_feedback(c, "comment", c.get("created_at"), (c.get("body") or "").strip())
                 for c in await self._list(f"/repos/{repo}/issues/{number}/comments", token)]
        return sorted((f for f in found if f is not None and f.body and INTAKE_MARKER not in f.body),
                      key=lambda f: f.at)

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
        if resp.status_code in (404, 422):  # already gone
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
        for run in runs:
            name = str(run.get("name") or "check")
            if run.get("status") != "completed":
                pending.append(name)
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
        return CheckStatus(pending=tuple(sorted(set(pending))), failed=tuple(sorted(set(failed))))

    async def failed_checks(self, repo: str, sha: str) -> list[CheckFailure]:
        token = await self._installation_token(repo, {"checks": "read", "statuses": "read"}, {"actions": "read"})
        commit = quote(sha, safe="")
        runs, _ = await self._all_pages(f"/repos/{repo}/commits/{commit}/check-runs", token, "check_runs",
                                        f"the checks of {sha[:12]}", {"filter": "latest"})
        found: list[CheckFailure] = []
        for run in runs:
            if run.get("status") != "completed" or run.get("conclusion") in PASSED_CONCLUSIONS:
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
        try:
            async with httpx.AsyncClient(timeout=30) as plain:
                log_resp = await plain.get(location)
        except httpx.HTTPError:
            return ""
        if log_resp.status_code != 200:
            return ""
        lines = log_resp.text[-LOG_TAIL_BYTES:].splitlines()[-LOG_TAIL_LINES:]
        # Each line starts with an ISO timestamp; drop it.
        return "\n".join(_LOG_TIMESTAMP.sub("", line) for line in lines)

    async def merge_pull_request(self, repo: str, number: int, sha: str) -> str:
        token = await self._installation_token(repo, {"pull_requests": "write", "contents": "write"},
                                               WORKFLOWS_IF_GRANTED)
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
        resp = await self._request(
            "GET", path, token,
            params={"per_page": 100})
        if resp.status_code != 200:
            raise GitHostError(f"could not compare {base} with {head} (HTTP {resp.status_code}) "
                               f"{_message(resp)}".strip())
        data = resp.json()
        commits = tuple((str(c.get("sha") or ""), str((c.get("commit") or {}).get("message") or "").split("\n", 1)[0])
                        for c in data.get("commits") or [])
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
        token = await self._installation_token(repo, {"contents": "write"})
        resp = await self._request("POST", f"/repos/{repo}/releases", token, json={
            "tag_name": tag, "target_commitish": sha, "name": tag, "generate_release_notes": True})
        if resp.status_code != 201:
            raise GitHostError(f"could not create release {tag} (HTTP {resp.status_code}) {_message(resp)}".strip())
        return str(resp.json().get("html_url") or "")

    # The claude/** ruleset (README, Install step 1), checked with read-only calls

    async def _rule_types(self, repo: str, branch: str, token: str) -> frozenset[str]:
        rules = await self._list(f"/repos/{repo}/rules/branches/{_ref(branch)}", token)
        return frozenset(str(r.get("type") or "") for r in rules if isinstance(r, dict))

    async def _tag_rule_types(self, repo: str, token: str) -> frozenset[str]:
        """Rule types of the active tag rulesets (the repository's and its owner's) that cover
        every tag. Rulesets limited to some tag patterns are not counted: Taskpod cannot tell
        which tags a repository's workflows react to."""
        found: set[str] = set()
        listed = await self._request("GET", f"/repos/{repo}/rulesets", token,
                                     params={"targets": "tag", "includes_parents": "true", "per_page": 100})
        if listed.status_code != 200:
            raise GitHostError(f"could not list the tag rulesets of {repo} (HTTP {listed.status_code}) "
                               f"{_message(listed)}".strip())
        for item in listed.json():
            if not isinstance(item, dict) or item.get("target") != "tag" or item.get("enforcement") != "active":
                continue
            resp = await self._request("GET", f"/repos/{repo}/rulesets/{int(item['id'])}", token,
                                       params={"includes_parents": "true"})
            if resp.status_code != 200:
                raise GitHostError(f"could not read ruleset {item.get('name')!r} of {repo} "
                                   f"(HTTP {resp.status_code}) {_message(resp)}".strip())
            ruleset = resp.json()
            ref_name = (ruleset.get("conditions") or {}).get("ref_name") or {}
            if "~ALL" not in (ref_name.get("include") or []) or ref_name.get("exclude"):
                continue
            found |= {str(r.get("type") or "") for r in ruleset.get("rules") or [] if isinstance(r, dict)}
        return frozenset(found)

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
            tag_rules=await self._tag_rule_types(repo, token),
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
        for inst in await self._list("/app/installations", app_jwt):
            resp = await self._request("POST", f"/app/installations/{inst['id']}/access_tokens", app_jwt,
                                       json={"permissions": {"metadata": "read"}})
            if resp.status_code != 201:
                raise GitHostError(f"could not mint an installation token (HTTP {resp.status_code}) "
                                   f"{_message(resp)}".strip())
            repos, _ = await self._all_pages("/installation/repositories", resp.json()["token"], "repositories",
                                             "the installation's repositories")
            found += [str(r["full_name"]) for r in repos if isinstance(r, dict) and r.get("full_name")]
        return sorted(set(found))


def _feedback(item: dict, kind: str, at: str | None, body: str, **extra) -> Feedback | None:
    """One feedback item, or None for Taskpod's own comments and for authors without write access."""
    if REVISION_MARKER in body or item.get("author_association") not in TRUSTED_ASSOCIATIONS:
        return None
    try:
        when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None
    return Feedback(kind=kind, author=(item.get("user") or {}).get("login", "unknown"), body=body, at=when, **extra)


def _message(resp: httpx.Response) -> str:
    """GitHub's error message, if the body has one. Never contains a token."""
    try:
        return str(resp.json().get("message", ""))[:300]
    except (ValueError, AttributeError):
        return ""
