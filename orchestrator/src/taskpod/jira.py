"""Jira intake (BUILD_SPEC 15.4): a Jira issue labelled `TASKPOD_JIRA_LABEL` in a mapped project
becomes a task, like a labelled GitHub issue.

Jira Cloud REST API v3, checked against Atlassian's OpenAPI document (swagger-v3.v3.json):
- `GET /rest/api/3/search/jql` (the old `/search` is deprecated): `jql`, `fields`, `maxResults`,
  `nextPageToken`; answers `issues`, `nextPageToken`, `isLast`. The JQL must be bounded: it always
  names the mapped projects.
- `GET /rest/api/3/issue/{key}/changelog`: `startAt`/`maxResults` pages of `values` with `id`,
  `author`, `created`, `items[]` (`field`, `fieldId`, `fromString`, `toString`), oldest first.
- `GET /rest/api/3/issue/{key}`: `fields`.
- `GET`/`POST /rest/api/3/issue/{key}/comment`: bodies in Atlassian Document Format (ADF).
- `author.emailAddress` "may be returned as null" depending on the user's privacy settings, so a
  Taskpod user links their Jira account ID; an email matches only when Jira shows it.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone

import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError

from taskpod import intake
from taskpod.db.models import IntakeItem, IntakeRecord, User
from taskpod.git.base import GitHostError
from taskpod.logs import audit

log = logging.getLogger("taskpod.jira")

SOURCE = "jira_issue"
MAX_PAGES = 10
MAX_CHANGELOG_PAGES = 100
_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,49}-[0-9]{1,10}$")
_PROJECT = re.compile(r"^[A-Z][A-Z0-9_]{0,49}$")
_ACCOUNT = re.compile(r"^[A-Za-z0-9:_-]{6,128}$")
_PROFILE = re.compile(r"/people/([A-Za-z0-9:_-]{6,128})/?(?:[?#].*)?$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
STATUS: dict = {"at": None, "errors": [], "projects": 0}


class JiraError(Exception):
    """Never contains the API token."""


@dataclass(frozen=True)
class JiraIssue:
    key: str
    project: str
    summary: str
    description: str
    updated: str
    creator_id: str  # who created it; unlike the reporter, nobody can change that
    creator_email: str | None
    id: str = ""  # stays the same when the issue moves to another project, unlike the key


@dataclass(frozen=True)
class Actor:
    event_id: str  # changelog history id, or "created" when the label came with the issue
    account_id: str
    email: str | None
    name: str
    at: datetime | None = None  # when the label was added, if Jira's answer says
    former_keys: tuple[str, ...] = ()  # the issue's keys before it was moved here


@dataclass(frozen=True)
class JiraComment:
    author: str
    body: str
    at: str
    account_id: str = ""
    email: str | None = None


def adf_text(node) -> str:
    """Plain text (Markdown-ish) of an Atlassian Document Format node."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_text(n) for n in node)
    kind = node.get("type")
    content = node.get("content") or []
    attrs = node.get("attrs") or {}
    if kind == "text":
        return node.get("text", "")
    if kind == "hardBreak":
        return "\n"
    if kind in ("mention", "emoji"):
        return attrs.get("text") or attrs.get("shortName") or ""
    if kind == "inlineCard":
        return attrs.get("url", "")
    if kind == "codeBlock":
        return f"```{attrs.get('language') or ''}\n{adf_text(content)}\n```\n\n"
    if kind == "heading":
        return "#" * int(attrs.get("level") or 1) + " " + adf_text(content) + "\n\n"
    if kind in ("bulletList", "orderedList"):
        items = [adf_text(c).strip() for c in content]
        marks = [f"{i}." for i in range(1, len(items) + 1)] if kind == "orderedList" else ["-"] * len(items)
        return "\n".join(f"{m} {t}" for m, t in zip(marks, items)) + "\n\n"
    if kind in ("paragraph", "blockquote", "panel"):
        text = adf_text(content)
        return ("> " + text if kind == "blockquote" else text) + "\n\n"
    return adf_text(content)


def adf_doc(text: str) -> dict:
    """A comment body: one paragraph per line block, links as plain text."""
    paragraphs = [p for p in text.split("\n\n") if p.strip()]
    return {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": p}]} for p in paragraphs]}


def parse_account(value: str) -> str | None:
    """A Jira account ID from what a user typed: the ID, their profile URL, or an email.
    None for an empty value; ValueError when it is none of these."""
    value = (value or "").strip()
    if not value:
        return None
    m = _PROFILE.search(value)
    if m:
        return m.group(1)
    if _EMAIL.match(value):
        return value.lower()
    if _ACCOUNT.match(value):
        return value
    raise ValueError("Enter your Jira account ID, your Jira profile URL, or the email Jira shows for you.")


class JiraClient:
    def __init__(self, base_url: str, email: str, api_token: str, *, transport: httpx.AsyncBaseTransport | None = None):
        auth = base64.b64encode(f"{email}:{api_token}".encode()).decode()
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(base_url=self.base_url, transport=transport, timeout=20.0,
                                         headers={"Authorization": f"Basic {auth}", "Accept": "application/json",
                                                  "User-Agent": "Taskpod"})

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, **params) -> dict:
        try:
            resp = await self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise JiraError(f"Jira could not be reached ({type(exc).__name__})") from exc
        if resp.status_code != 200:
            raise JiraError(f"Jira answered HTTP {resp.status_code} for {path.split('?')[0]}{_message(resp)}")
        return resp.json()

    async def search(self, projects: list[str], label: str) -> list[JiraIssue]:
        quoted = ", ".join(f'"{p}"' for p in projects)
        jql = f'project in ({quoted}) AND labels = "{label}" AND statusCategory != Done ORDER BY updated DESC'
        found: list[JiraIssue] = []
        token = None
        for _ in range(MAX_PAGES):
            params = {"jql": jql, "fields": "summary,description,project,updated,creator", "maxResults": 50}
            if token:
                params["nextPageToken"] = token
            data = await self._get("/rest/api/3/search/jql", **params)
            for i in data.get("issues") or []:
                f = i.get("fields") or {}
                key = str(i.get("key") or "")
                if not _KEY.match(key):
                    continue
                creator = f.get("creator") or {}
                found.append(JiraIssue(
                    key=key, project=str((f.get("project") or {}).get("key") or key.split("-")[0]),
                    summary=str(f.get("summary") or ""), description=adf_text(f.get("description")).strip(),
                    updated=str(f.get("updated") or ""), creator_id=str(creator.get("accountId") or ""),
                    creator_email=creator.get("emailAddress"), id=str(i.get("id") or key)))
            token = data.get("nextPageToken")
            if data.get("isLast", True) or not token:
                break
        return found

    async def label_actor(self, issue: JiraIssue, label: str) -> Actor | None:
        """Who added the label last; the issue's creator when the issue was created with it, i.e. when no
        change added it and the first change of the labels, if any, found it there already. Labels
        are compared without case, as JQL does."""
        wanted = label.casefold()
        latest, first_before = None, None
        former_keys: list[str] = []
        for h in await self._changelog(issue.key):
            for item in h.get("items") or []:
                if str(item.get("field")).lower() == "key" and item.get("fromString"):
                    former_keys.append(str(item["fromString"]))
                if item.get("field") != "labels":
                    continue
                before = set((item.get("fromString") or "").casefold().split())
                after = set((item.get("toString") or "").casefold().split())
                if first_before is None:
                    first_before = before
                if wanted in after and wanted not in before:
                    a = h.get("author") or {}
                    latest = Actor(event_id=str(h.get("id")), account_id=str(a.get("accountId") or ""),
                                   email=a.get("emailAddress"), name=str(a.get("displayName") or ""),
                                   at=_time(h.get("created")))
        created_with_it = first_before is None or wanted in first_before
        if latest is None and created_with_it and issue.creator_id:
            latest = Actor(event_id="created", account_id=issue.creator_id, email=issue.creator_email, name="")
        return replace(latest, former_keys=tuple(former_keys)) if latest else None

    async def _changelog(self, key: str) -> list[dict]:
        """All of the issue's changes, oldest first. JiraError rather than a part of them."""
        found: list[dict] = []
        for _ in range(MAX_CHANGELOG_PAGES):
            data = await self._get(f"/rest/api/3/issue/{key}/changelog", startAt=len(found), maxResults=100)
            values = data.get("values") or []
            found += values
            if data.get("isLast", len(found) >= int(data.get("total") or 0)):
                return found
            if not values:
                break
        raise JiraError("Jira did not return the whole history of the issue")

    async def vouched_text(self, issue: JiraIssue, actor: Actor) -> tuple[JiraIssue, list[str]]:
        """The issue with its text as it is now, and the names of those who edited the text after
        `actor` labelled it (or created it with the label), other than `actor`.

        The text is read before the history, so an edit in between is found. It is not the text of
        the search, whose index can lag behind the issue."""
        data = await self._get(f"/rest/api/3/issue/{issue.key}", fields="summary,description")
        f = data.get("fields") or {}
        now = replace(issue, summary=str(f.get("summary") or ""), description=adf_text(f.get("description")).strip())
        if actor.at is None and actor.event_id != "created":
            raise JiraError("Jira does not say when the label was added")
        others = set()
        for h in await self._changelog(issue.key):
            if not any(str(i.get(name)).lower() in ("summary", "description")
                       for i in h.get("items") or [] for name in ("field", "fieldId")):
                continue
            at, a = _time(h.get("created")), h.get("author") or {}
            if actor.at is not None and at is not None and at < actor.at:
                continue
            if not a.get("accountId") or a["accountId"] != actor.account_id:
                others.add(str(a.get("displayName") or "someone Jira does not name"))
        return now, sorted(others)

    async def comments(self, key: str) -> list[JiraComment]:
        """The comments (the newest 1,000), oldest first, without Taskpod's own."""
        out, start = [], 0
        for _ in range(MAX_PAGES):
            data = await self._get(f"/rest/api/3/issue/{key}/comment", orderBy="-created", startAt=start,
                                   maxResults=100)
            batch = data.get("comments") or []
            for c in batch:
                body = adf_text(c.get("body")).strip()
                if body and intake.INTAKE_TAG not in body:
                    a = c.get("author") or {}
                    out.append(JiraComment(author=str(a.get("displayName") or "someone"), body=body,
                                           at=str(c.get("created") or "")[:10],
                                           account_id=str(a.get("accountId") or ""), email=a.get("emailAddress")))
            start += len(batch)
            if not batch or start >= int(data.get("total") or 0):
                break
        return out[::-1]

    async def add_comment(self, key: str, text: str) -> None:
        try:
            resp = await self._client.post(f"/rest/api/3/issue/{key}/comment", json={"body": adf_doc(text)})
        except httpx.HTTPError as exc:
            raise JiraError(f"Jira could not be reached ({type(exc).__name__})") from exc
        if resp.status_code not in (200, 201):
            raise JiraError(f"Jira refused the comment (HTTP {resp.status_code}){_message(resp)}")


def _time(value: object) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))  # 2026-12-06T10:00:00.000+0000
    except ValueError:
        return None
    return at if at.tzinfo else None


def _message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        msgs = (data.get("errorMessages") or []) + list((data.get("errors") or {}).values())
        return (": " + "; ".join(str(m) for m in msgs))[:300] if msgs else ""
    except (ValueError, AttributeError):
        return ""


def build_prompt(issue: JiraIssue, base_url: str, actor: Actor, comments: list[JiraComment], left_out: int = 0) -> str:
    """`left_out`: how many comments by other people are not among `comments`."""
    who = actor.name or actor.email or actor.account_id
    parts = [issue.summary.strip(), "", issue.description or "_The issue has no description._", "", "---",
             f"Jira issue {issue.key} ({base_url}/browse/{issue.key}), handed to Taskpod by {who}."]
    if left_out:
        parts += ["", f"{left_out} comment{'s' if left_out != 1 else ''} on the issue left out: written by people who "
                      "neither handed it to Taskpod nor linked their Jira account in Taskpod."]
    if comments:
        parts += ["", "Comments by the person who handed it over and by Taskpod users, oldest first:"]
        for c in comments[-intake.MAX_COMMENTS:]:
            parts += ["", f"**{c.author}** ({c.at}):", c.body]
    prompt = "\n".join(parts)
    return prompt if len(prompt) <= intake.MAX_PROMPT else prompt[:intake.MAX_PROMPT] + "\n\n[cut: the issue is longer]"


def _comment(outcome: str, label: str, link: str | None, detail: str) -> str:
    tag = intake.INTAKE_TAG
    if outcome == IntakeItem.CREATED:
        return f"{tag} Taskpod started a task: {link}\n\nIts pull request links back to this issue."
    if outcome == IntakeItem.UNLINKED:
        return (f"{tag} The label {label} was added, but no Taskpod user has linked that Jira account. "
                "Link it on Taskpod's My token page, then remove the label and add it again.")
    if outcome == IntakeItem.NOT_READY:
        return f"{tag} Taskpod cannot start a task for you yet: {detail} Then remove the label and add it again."
    return f"{tag} Taskpod did not start a task: {detail}"


def _older_records(issue: JiraIssue, actor: Actor):
    """The records of this label event by earlier versions: `<KEY>@<history id>` (history IDs are
    unique per site), or `<KEY>@created`. They also recorded `created` for a label added in another
    case than configured, so such a record covers every addition before it."""
    created = IntakeRecord.key.in_([f"{k}@created" for k in (issue.key, *actor.former_keys)])
    if actor.event_id == "created":
        return created
    same = IntakeRecord.key.endswith(f"@{actor.event_id}", autoescape=True)
    return same if actor.at is None else or_(same, and_(created, IntakeRecord.at >= actor.at))


class JiraIntake:
    def __init__(self, settings, sessions, git, client: JiraClient | None = None):
        self.settings = settings
        self.sessions = sessions
        self.git = git
        self.client = client or JiraClient(settings.jira_url, settings.jira_email, settings.jira_api_token)
        self._seen: dict[str, str] = {}

    async def poll(self) -> int:
        s = self.settings
        if not s.jira_enabled:
            return 0
        projects = sorted(s.jira_projects)
        errors, created = [], 0
        try:
            issues = await self.client.search(projects, s.jira_label)
        except JiraError as exc:
            errors.append(str(exc))
            issues = []
        for issue in issues:
            try:
                created += await self._issue(issue)
            except (JiraError, GitHostError) as exc:
                errors.append(f"{issue.key}: {exc}")
            except Exception as exc:  # one issue must not stop the others
                log.exception("jira intake failed", extra={"ref": issue.key})
                errors.append(f"{issue.key}: unexpected error ({type(exc).__name__})")
        STATUS.update(at=datetime.now(timezone.utc), errors=errors[:20], projects=len(projects))
        if errors:
            log.warning("jira intake had errors", extra={"errors": errors[:5]})
        return created

    async def _issue(self, issue: JiraIssue) -> int:
        if self._seen.get(issue.key) == issue.updated:
            return 0
        repo = self.settings.jira_projects.get(issue.project)
        actor = await self.client.label_actor(issue, self.settings.jira_label)
        if actor is None or not repo:
            self._seen[issue.key] = issue.updated
            return 0
        # IDs, not the issue's key: that changes when the issue moves to another project.
        key = f"jira:{issue.id}@{actor.event_id}"
        if await intake.handled(self.sessions, SOURCE, key, _older_records(issue, actor)):
            self._seen[issue.key] = issue.updated
            return 0
        who = actor.email or actor.account_id
        try:
            outcome, detail, task_id = await self._create(issue, repo, actor, key)
            if outcome != IntakeItem.CREATED:
                await intake.record(self.sessions, source=SOURCE, key=key, ref=issue.key, actor=who, outcome=outcome)
        except IntegrityError:
            return 0
        audit(log, "jira_intake", ref=issue.key, outcome=outcome, task_id=str(task_id) if task_id else None)
        link = None
        if task_id:
            base = self.settings.public_url
            link = f"{base}/tasks/{task_id}" if base else f"Taskpod task {task_id}"
        try:
            await self.client.add_comment(issue.key, _comment(outcome, self.settings.jira_label, link, detail))
        except JiraError as exc:
            log.warning("could not comment on the Jira issue", extra={"ref": issue.key, "error": str(exc)})
        self._seen[issue.key] = issue.updated
        return 1 if outcome == IntakeItem.CREATED else 0

    async def _user(self, actor: Actor) -> User | None:
        conds = [User.jira_account == actor.account_id]
        if actor.email:
            email = actor.email.lower()
            conds += [User.jira_account == email, (User.jira_account.is_(None)) & (func.lower(User.email) == email)]
        async with self.sessions() as s:
            rows = (await s.execute(select(User).where(or_(*conds)))).scalars().all()
        # An explicit link wins over an email that only matches the login's address.
        rows = sorted(rows, key=lambda u: u.jira_account is None)
        return rows[0] if rows else None

    async def _trusted(self, actor: Actor, comments: list[JiraComment]) -> list[JiraComment]:
        """The comments by the labeller and by Taskpod's users, matched to accounts as in `_user`.
        Anyone else who may comment, a customer for example, does not get to write the prompt."""
        async with self.sessions() as s:
            rows = (await s.execute(select(User.jira_account, User.email).where(User.disabled_at.is_(None)))).all()
        known = {actor.account_id, (actor.email or "").lower()}
        known |= {account or (email or "").lower() for account, email in rows}
        known.discard("")
        return [c for c in comments if c.account_id in known or (c.email or "").lower() in known]

    async def _create(self, issue: JiraIssue, repo: str, actor: Actor, key: str):
        user = await self._user(actor)
        if user is None:
            return IntakeItem.UNLINKED, "", None
        not_ready = intake.readiness(user, "My token")
        if not_ready:
            return IntakeItem.NOT_READY, not_ready, None
        issue, others = await self.client.vouched_text(issue, actor)
        if others:
            since = "the issue was created" if actor.event_id == "created" else "the label was added"
            return IntakeItem.REJECTED, (f"the summary or description was edited after {since}, by "
                                         f"{', '.join(others)}. Read the issue again, then remove the label and "
                                         "add it again."), None
        base = await self.git.default_branch(repo)
        comments = await self.client.comments(issue.key)
        trusted = await self._trusted(actor, comments)
        url = f"{self.client.base_url}/browse/{issue.key}"
        return await intake.create_task(
            self.sessions, self.settings, user.id, source=SOURCE, key=key, ref=issue.key,
            actor=actor.email or actor.account_id, repo=repo, title=issue.summary or issue.key,
            prompt=build_prompt(issue, self.client.base_url, actor, trusted, len(comments) - len(trusted)),
            base_branch=base, url=url, ticket_key=issue.key)


def valid_project(key: str) -> bool:
    return bool(_PROJECT.match(key))
