"""GitHub App client (BUILD_SPEC sections 10.2 and 10.4).

Sandboxes get an installation token for one repository with `contents: write` only.
The orchestrator opens PRs with its own token (`pull_requests: write`), which never
reaches a sandbox.
"""

from __future__ import annotations

import time
from datetime import datetime

import httpx
import jwt

from taskpod.git.base import REVISION_MARKER, Feedback, GitHostError, PullRequestSpec, PullRequestState

# Only feedback from people with write access to the repository reaches the agent: on a public
# repository anyone can comment, and the run uses the submitter's Claude seat and push token.
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")
MAX_PAGES = 10


def api_base_for(host: str) -> str:
    return "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"


class GitHubApp:
    def __init__(self, app_id: str, private_key: str, host: str = "github.com",
                 client: httpx.AsyncClient | None = None):
        self._app_id = app_id
        self._private_key = private_key
        self._client = client or httpx.AsyncClient(
            base_url=api_base_for(host),
            timeout=30,
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )

    def _app_jwt(self) -> str:
        issued = int(time.time()) - 60
        payload = {"iat": issued, "exp": issued + 540, "iss": self._app_id}
        return jwt.encode(payload, self._private_key, algorithm="RS256")

    async def _request(self, method: str, url: str, token: str, **kwargs) -> httpx.Response:
        try:
            return await self._client.request(
                method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs
            )
        except httpx.HTTPError as exc:
            raise GitHostError(f"{method} {url}: {type(exc).__name__}") from exc

    async def _installation_token(self, repo: str, permissions: dict[str, str]) -> str:
        app_jwt = self._app_jwt()
        resp = await self._request("GET", f"/repos/{repo}/installation", app_jwt)
        if resp.status_code == 404:
            raise GitHostError(f"GitHub App is not installed on {repo}")
        if resp.status_code != 200:
            # 401 here usually means the App JWT was rejected, e.g. a clock off by minutes.
            raise GitHostError(f"GitHub rejected the App for {repo} (HTTP {resp.status_code}) {_message(resp)}".strip())
        installation_id = resp.json()["id"]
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
        return await self._installation_token(repo, {"contents": "write"})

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

        resp = await self._request(
            "POST", f"/repos/{pr.repo}/pulls", token,
            json={"title": pr.title, "body": pr.body, "base": pr.base, "head": pr.head},
        )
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
        return PullRequestState(number=number, state=state, head=head.get("ref", "") if same_repo else "",
                                url=data.get("html_url", ""))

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

    async def delete_branch(self, repo: str, branch: str) -> bool:
        if not branch.startswith("claude/"):
            raise GitHostError(f"refusing to delete {branch}: not a Taskpod work branch")
        token = await self._installation_token(repo, {"contents": "write"})
        resp = await self._request("DELETE", f"/repos/{repo}/git/refs/heads/{branch}", token)
        if resp.status_code == 204:
            return True
        if resp.status_code in (404, 422):  # already gone
            return False
        raise GitHostError(f"could not delete {branch} (HTTP {resp.status_code}) {_message(resp)}".strip())

    async def branch_exists(self, repo: str, branch: str) -> bool:
        token = await self._installation_token(repo, {"contents": "read"})
        resp = await self._request("GET", f"/repos/{repo}/git/ref/heads/{branch}", token)
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        raise GitHostError(f"could not look up {branch} (HTTP {resp.status_code}) {_message(resp)}".strip())

    async def list_branches(self, repo: str) -> list[str]:
        token = await self._installation_token(repo, {"contents": "read"})
        return [b["name"] for b in await self._list(f"/repos/{repo}/branches", token)
                if isinstance(b, dict) and isinstance(b.get("name"), str)]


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
