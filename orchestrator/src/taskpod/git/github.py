"""GitHub App client (BUILD_SPEC sections 10.2 and 10.4).

Sandboxes get an installation token for one repository with `contents: write` only.
The orchestrator opens PRs with its own token (`pull_requests: write`), which never
reaches a sandbox.
"""

from __future__ import annotations

import time

import httpx
import jwt

from taskpod.git.base import GitHostError, PullRequestSpec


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


def _message(resp: httpx.Response) -> str:
    """GitHub's error message, if the body has one. Never contains a token."""
    try:
        return str(resp.json().get("message", ""))[:300]
    except (ValueError, AttributeError):
        return ""
