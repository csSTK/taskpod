"""The GitHub App: from Helm values, or created on the admin page with GitHub's manifest flow.

Without `git.githubApp` in the Helm values Taskpod starts without an App. An admin then creates one
from the admin page: Taskpod sends a manifest (name, permissions, no webhook) to GitHub, the admin
confirms it there, and GitHub redirects back with a one-time code that Taskpod exchanges for the
App's id and private key (https://docs.github.com/apps/sharing-github-apps/registering-a-github-app-from-a-manifest).
The key is stored in Postgres, encrypted with the master key like users' tokens (vault).

`AppProvider` is what the orchestrator uses as its Git host. It hands every call to the current
App, and until there is one raises GitHostError, so tasks fail with a message that names the fix
instead of the process crashing. Values from Helm always win over a stored App.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass

import httpx
from sqlalchemy import delete, select

from taskpod import vault
from taskpod.db.models import GitHubAppRow
from taskpod.git.base import GitHostError
from taskpod.git.github import GitHubApp, api_base_for

log = logging.getLogger("taskpod.github_app")

NOT_SET_UP = ("The GitHub App is not set up yet. An admin can create it on the admin page "
              "(GitHub App → Create GitHub App).")
# Associated data for the stored private key: a fixed id, so the ciphertext cannot pass for a
# user's token (those use the user id) and vice versa.
KEY_AAD = uuid.uuid5(uuid.NAMESPACE_URL, "taskpod:github-app-private-key")
RELOAD_SECONDS = 10
STATE_KEY = "github_app_state"
MAX_NAME = 34  # GitHub's limit for App names
_OWNER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")

# What Taskpod needs (README, Install step 1). Workflows: write only when the admin asks for it:
# with it, a sandbox could push a workflow to a claude/** branch, which then runs with the
# repository's Actions secrets.
PERMISSIONS = {"contents": "write", "pull_requests": "write", "checks": "read", "statuses": "read",
               "issues": "write", "actions": "read", "metadata": "read"}


class SetupError(Exception):
    pass


@dataclass(frozen=True)
class StoredApp:
    app_id: str
    slug: str
    html_url: str
    owner: str
    source: str  # "values" or "database"


class AppProvider:
    """The orchestrator's Git host: delegates to the configured GitHub App, if any."""

    def __init__(self, settings, sessionmaker=None, *, factory=GitHubApp):
        self._settings = settings
        self._sessions = sessionmaker
        self._factory = factory
        self._app: GitHubApp | None = None
        self._loaded_at = 0.0
        self.stored: StoredApp | None = None
        if settings.github_app_id and settings.github_app_private_key:
            self._app = factory(settings.github_app_id, settings.github_app_private_key, settings.git_host,
                                api_host=settings.git_api_host)
            self.stored = StoredApp(settings.github_app_id, "", "", "", "values")

    @property
    def configured(self) -> bool:
        return self._app is not None

    @property
    def from_values(self) -> bool:
        return self.stored is not None and self.stored.source == "values"

    async def load(self, *, force: bool = False) -> bool:
        """Pick up an App stored in the database (by this or another process). Throttled."""
        if self._app is not None or self._sessions is None:
            return self._app is not None
        now = time.monotonic()
        if not force and now - self._loaded_at < RELOAD_SECONDS:
            return False
        self._loaded_at = now
        try:
            async with self._sessions() as s:
                row = (await s.execute(select(GitHubAppRow))).scalar_one_or_none()
        except Exception as exc:
            log.warning("reading the stored GitHub App failed", extra={"error": f"{type(exc).__name__}: {exc}"})
            return False
        if row is None:
            return False
        try:
            key = vault.decrypt(vault.load_master_key(self._settings.master_key), KEY_AAD, row.private_key)
        except vault.VaultError:
            log.error("the stored GitHub App key could not be decrypted (was the master key changed?)")
            return False
        self._use(row, key)
        return True

    def _use(self, row: GitHubAppRow, key: str) -> None:
        self._app = self._factory(row.app_id, key, self._settings.git_host, api_host=self._settings.git_api_host)
        self.stored = StoredApp(row.app_id, row.slug, row.html_url, row.owner, "database")
        log.info("using the GitHub App from the database", extra={"app_id": row.app_id, "slug": row.slug})

    async def current(self) -> GitHubApp:
        if self._app is None:
            await self.load()
        if self._app is None:
            raise GitHostError(NOT_SET_UP)
        return self._app

    async def save(self, s, *, app_id: str, slug: str, html_url: str, owner: str, pem: str,
                   user_id: uuid.UUID | None) -> None:
        """Store a newly created App and start using it. The caller commits."""
        stored = vault.encrypt(vault.load_master_key(self._settings.master_key), KEY_AAD, pem)
        row = await s.get(GitHubAppRow, 1)
        if row is None:
            row = GitHubAppRow(id=1)
            s.add(row)
        row.app_id, row.slug, row.html_url, row.owner = app_id, slug, html_url, owner
        row.private_key, row.created_by = stored, user_id
        await s.flush()
        if not self.from_values:
            old, self._app = self._app, None
            self._use(row, pem)
            if old is not None:
                await old.aclose()

    async def forget(self) -> None:
        """Delete the App stored in the database and stop using it. An App from Helm values stays."""
        if self.from_values or self._sessions is None:
            return
        async with self._sessions() as s, s.begin():
            await s.execute(delete(GitHubAppRow))
        # Not closed: a request or the reconcile loop may be in the middle of a call.
        self._app, self.stored = None, None

    async def aclose(self) -> None:
        if self._app is not None:
            await self._app.aclose()

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        async def call(*args, **kwargs):
            return await getattr(await self.current(), name)(*args, **kwargs)
        call.__name__ = name
        return call


# The manifest flow

def new_state(session: dict) -> str:
    state = secrets.token_urlsafe(24)
    session[STATE_KEY] = state
    return state


def take_state(session: dict, state: str) -> bool:
    expected = session.pop(STATE_KEY, None)
    return bool(expected) and secrets.compare_digest(str(expected), str(state or ""))


def default_name(base_url: str) -> str:
    host = re.sub(r"^https?://", "", base_url).split("/", 1)[0].split(":", 1)[0]
    return f"Taskpod {host}"[:MAX_NAME].strip()


def manifest(base_url: str, name: str, *, workflows: bool) -> dict:
    """The App Taskpod needs: private, no webhook, the permissions of README Install step 1."""
    base = base_url.rstrip("/")
    permissions = dict(PERMISSIONS)
    if workflows:
        permissions["workflows"] = "write"
    return {
        "name": (name.strip() or default_name(base))[:MAX_NAME],
        "url": base,
        "hook_attributes": {"url": f"{base}/healthz", "active": False},
        "redirect_url": f"{base}/admin/github-app/callback",
        "setup_url": f"{base}/admin#repositories",
        "setup_on_update": True,
        "public": False,
        "default_permissions": permissions,
        "default_events": [],
    }


def create_url(git_host: str, owner: str, state: str) -> str:
    """Where the admin's browser posts the manifest: their own account, or an organization."""
    owner = owner.strip()
    if owner and not _OWNER.match(owner):
        raise SetupError(f"{owner!r} is not a GitHub account or organization name.")
    base = f"https://{git_host}"
    path = f"/organizations/{owner}/settings/apps/new" if owner else "/settings/apps/new"
    return f"{base}{path}?state={state}"


async def convert(git_host: str, code: str, client: httpx.AsyncClient | None = None, *,
                  api_host: str = "") -> dict:
    """Exchange the one-time code for the App's id, slug, page, owner and private key."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", code or ""):
        raise SetupError("GitHub sent no valid code. Start again from the admin page.")
    own = client is None
    client = client or httpx.AsyncClient(timeout=30)
    try:
        resp = await client.post(f"{api_base_for(git_host, api_host)}/app-manifests/{code}/conversions",
                                 headers={"Accept": "application/vnd.github+json"})
    except httpx.HTTPError as exc:
        raise SetupError(f"GitHub could not be reached: {type(exc).__name__}") from None
    finally:
        if own:
            await client.aclose()
    if resp.status_code != 201:
        raise SetupError(f"GitHub did not hand over the App (HTTP {resp.status_code}). The code is valid "
                         "for one hour and only once: start again from the admin page.")
    data = resp.json()
    try:
        return {"app_id": str(data["id"]), "slug": str(data["slug"]), "html_url": str(data["html_url"]),
                "owner": str((data.get("owner") or {}).get("login") or ""), "pem": str(data["pem"])}
    except (KeyError, TypeError):
        raise SetupError("GitHub's answer had no App id or key.") from None


def manifest_json(m: dict) -> str:
    return json.dumps(m, separators=(",", ":"))
