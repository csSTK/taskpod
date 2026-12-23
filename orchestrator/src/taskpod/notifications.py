"""Notifications (BUILD_SPEC 15.3): tell a task's submitter when it needs them or is finished.

The worker compares each task's state with the last one its submitter was notified of
(`tasks.notified_state`), so no status change anywhere in the code has to remember to notify. A
new notable state adds one `notifications` row. Two channels read those rows:

- the browser: an open Taskpod page polls `GET /api/me/notifications` and shows a desktop
  notification for each new row, if the user turned that on in this browser;
- the user's webhook: a loop of its own POSTs a JSON body to the URL the user saved, with retries,
  so an endpoint that answers slowly never holds up the reconcile loop.

Webhook URLs come from users, so the orchestrator would call whatever they name. Unless
`notify_allow_private_hosts` is set, only https to public addresses is allowed, and the request
goes to the address that was checked (no second DNS lookup an attacker could answer differently).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from urllib.parse import urlsplit

import httpx
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from taskpod import usage, vault
from taskpod.db.models import (FailureReason, MergeState, Notification, Task, TaskAttempt, TaskStatus, User,
                               WebhookState)
from taskpod.logs import audit

log = logging.getLogger("taskpod.notifications")

KINDS = {
    "pr_opened": "Pull request opened",
    "pr_updated": "Pull request updated",
    "failed": "Failed",
    "stopped": "Stopped, work saved",
    "needs_input": "Needs your answers",
    "paused": "Paused: plan limit",
    "merged": "Pull request merged",
    "merge_failed": "Merge failed",
}
# The text of a `pr_updated` whose run made no commits. No kind of its own: receivers know the others.
UNCHANGED = "Revision finished, nothing to change"
WEBHOOK_PURPOSE = "webhook"
# Wait before each retry after a failed delivery; after the last one the notification is `failed`.
RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30))
TIMEOUT_SECONDS = 5.0  # for the DNS lookup, and again for the whole request up to the status line
LEASE = timedelta(minutes=2)  # how long a delivery that was started is left alone
SEND_BATCH = 20
# Finished tasks are compared for this long after they finished (or their merge was asked for);
# older ones cannot change on their own any more, and a rerun clears `finished_at`.
SCAN_WINDOW = timedelta(days=7)
MAX_URL_LENGTH = 2048
# A lookup blocks its thread for as long as the host's name server likes, even after the deadline.
# Its own small pool: the default one also runs every Kubernetes call.
_DNS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="webhook-dns")


class WebhookError(Exception):
    """A webhook URL that may not be saved, or a delivery that failed. Never contains the URL:
    it is often a secret (Slack, Discord and Teams put the credential in the path)."""


@dataclass(frozen=True)
class State:
    key: str
    kind: str
    text: str


def state(task: Task, end_reason: str | None = None) -> State | None:
    """The task's notable state, or None while nothing is worth a notification (queued, running,
    merging). The key changes whenever the same kind happens again (a new attempt, a new merge).
    `end_reason`: how the current attempt ended, for the text only."""
    a = task.attempt
    if task.merge_state == MergeState.MERGED:
        return State("merged", "merged", KINDS["merged"])
    if task.merge_state == MergeState.FAILED:
        at = task.merge_requested_at.isoformat() if task.merge_requested_at else str(a)
        detail = (task.merge_detail or "").strip().splitlines()
        text = KINDS["merge_failed"] + (f": {detail[0][:200]}" if detail else "")
        return State(f"merge_failed:{at}", "merge_failed", text)
    if task.merge_state in MergeState.OPEN:
        return None  # a merge fix runs as an attempt: its end is not news, the merge's is
    if task.status == TaskStatus.DONE:
        kind = "pr_updated" if task.revised_at is not None else "pr_opened"
        text = UNCHANGED if kind == "pr_updated" and end_reason == "no_changes" else KINDS[kind]
        return State(f"{a}:done", kind, text + (", but its final checks did not pass" if task.gate_failed else ""))
    if task.status == TaskStatus.FAILED:
        if task.failure_reason in FailureReason.SOFT:
            return State(f"{a}:failed", "stopped", KINDS["stopped"])
        reason = usage.END_REASONS.get(task.failure_reason or "", task.failure_reason or "")
        return State(f"{a}:failed", "failed", KINDS["failed"] + (f": {reason}" if reason else ""))
    if task.status == TaskStatus.NEEDS_INPUT:
        return State(f"{a}:needs_input", "needs_input", KINDS["needs_input"])
    if task.status == TaskStatus.WAITING and task.resume_at is not None:
        text = f"{KINDS['paused']}, resumes at {task.resume_at.strftime('%H:%M')} UTC"
        return State(f"{a}:paused:{task.resume_at.isoformat()}", "paused", text)
    return None


async def scan(s: AsyncSession, at: datetime) -> list[Notification]:
    """Add a notification for every task whose notable state changed. Call in a transaction."""
    since = at - SCAN_WINDOW
    recent = (await s.execute(select(Task).where(or_(
        Task.notified_state.is_(None),
        Task.finished_at.is_(None),
        Task.finished_at > since,
        Task.merge_requested_at > since,
    )))).scalars().all()
    changed = [t.id for t in recent if t.notified_state is None or ((st := state(t)) and st.key != t.notified_state)]
    if not changed:
        return []
    # Lock only those, and look again: another worker may have notified them meanwhile.
    tasks = list((await s.execute(
        select(Task).where(Task.id.in_(changed)).with_for_update(skip_locked=True)
        .execution_options(populate_existing=True))).scalars())
    users = {u.id: u for u in (await s.execute(
        select(User).where(User.id.in_({t.user_id for t in tasks})))).scalars()}
    ended = dict((await s.execute(select(TaskAttempt.task_id, TaskAttempt.end_reason).join(
        Task, (Task.id == TaskAttempt.task_id) & (Task.attempt == TaskAttempt.attempt)).where(
        Task.id.in_([t.id for t in tasks])))).all())
    made = []
    for task in tasks:
        st = state(task, ended.get(task.id))
        if task.notified_state is None:  # from before notifications: take the state silently
            task.notified_state = st.key if st else ""
            continue
        if st is None or st.key == task.notified_state:
            continue
        task.notified_state = st.key
        user = users.get(task.user_id)
        n = Notification(user_id=task.user_id, task_id=task.id, at=at, kind=st.kind, text=st.text,
                         webhook_state=WebhookState.PENDING if user and user.notify_webhook else WebhookState.NONE,
                         webhook_next_at=at)
        s.add(n)
        made.append(n)
    if made:
        await s.flush()
    return made


# The webhook URL

def _public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


@dataclass(frozen=True)
class Target:
    url: str
    host: str
    port: int
    ip: str  # the checked address the request goes to


def parse_url(url: str, *, allow_private: bool) -> tuple[str, str, int]:
    """Scheme, host (as sent: an internationalized name in its `xn--` form) and port of an
    acceptable webhook URL, without a DNS lookup."""
    url = (url or "").strip()
    if not url or len(url) > MAX_URL_LENGTH or any(c.isspace() for c in url):
        raise WebhookError("Enter a URL without spaces (at most 2048 characters).")
    try:
        parts = urlsplit(url)
        port = parts.port
        host = httpx.URL(url).raw_host.decode("ascii")  # what cannot be sent is refused here
    except (ValueError, httpx.InvalidURL) as exc:
        raise WebhookError("That is not a valid URL.") from exc
    schemes = ("https", "http") if allow_private else ("https",)
    if parts.scheme not in schemes:
        raise WebhookError("The URL must start with https://." if not allow_private
                           else "The URL must start with https:// or http://.")
    if not parts.hostname:
        raise WebhookError("The URL has no host.")
    if parts.username or parts.password:
        raise WebhookError("Put credentials in the URL path or query, not before the host.")
    return parts.scheme, host.lower(), port or (443 if parts.scheme == "https" else 80)


async def resolve(url: str, *, allow_private: bool) -> Target:
    """Check the URL and pick the address to send to. Every address the host resolves to must be
    public (unless allowed): otherwise a name with one public and one private address could pass."""
    _, host, port = parse_url(url, allow_private=allow_private)
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            infos = await asyncio.get_running_loop().run_in_executor(
                _DNS, partial(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM))
    except TimeoutError as exc:
        raise WebhookError(f"The host {host} could not be resolved in time.") from exc
    except (socket.gaierror, UnicodeError) as exc:
        raise WebhookError(f"The host {host} could not be resolved.") from exc
    ips = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    if not ips:
        raise WebhookError(f"The host {host} could not be resolved.")
    if not allow_private and not all(_public(ip) for ip in ips):
        raise WebhookError(f"The host {host} resolves to a private or internal address. "
                           "Ask an admin to set notifications.allowPrivateHosts if that is intended.")
    return Target(url=url.strip(), host=host, port=port, ip=str(ips[0]))


async def post(target: Target, body: dict, transport: httpx.AsyncBaseTransport | None = None) -> None:
    """POST to the checked address. TLS still verifies the certificate for the URL's host (SNI).

    A new client per request: a shared pool keys connections by address, so a connection opened
    for one host could be reused for another host behind the same address. Only the status line
    and headers are read: the body is the receiver's to choose, in size and in speed.
    """
    parts = urlsplit(target.url)
    ip = f"[{target.ip}]" if ":" in target.ip else target.ip
    pinned = parts._replace(netloc=f"{ip}:{target.port}").geturl()
    host_header = httpx.URL(target.url).netloc.decode("ascii")
    try:
        # httpx's timeout is per connect and per read; the outer one bounds the whole request.
        async with asyncio.timeout(TIMEOUT_SECONDS), httpx.AsyncClient(transport=transport) as client:
            async with client.stream("POST", pinned, json=body,
                                     headers={"Host": host_header, "User-Agent": "Taskpod"},
                                     extensions={"sni_hostname": target.host}, timeout=TIMEOUT_SECONDS,
                                     follow_redirects=False) as resp:
                status = resp.status_code
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise WebhookError("The webhook did not answer within 5 seconds.") from exc
    except httpx.HTTPError as exc:
        raise WebhookError(f"The webhook could not be reached ({type(exc).__name__}).") from exc
    if status >= 300:
        raise WebhookError(f"The webhook answered HTTP {status}.")


# Saving and sending

async def save_webhook(user: User, url: str, master_key: bytes, *, allow_private: bool) -> None:
    target = await resolve(url, allow_private=allow_private)
    user.notify_webhook = vault.encrypt(master_key, user.id, target.url, WEBHOOK_PURPOSE)
    user.notify_webhook_host = target.host
    audit(log, "webhook_saved", user_id=str(user.id), host=target.host)


def delete_webhook(user: User) -> None:
    user.notify_webhook = None
    user.notify_webhook_host = None
    audit(log, "webhook_deleted", user_id=str(user.id))


def task_url(public_url: str, task_id: uuid.UUID) -> str:
    return f"{public_url}/tasks/{task_id}" if public_url else f"/tasks/{task_id}"


def payload(n: Notification, task: Task, public_url: str) -> dict:
    """The webhook body. `text` and `content` carry one readable line, so Slack, Mattermost,
    Rocket.Chat (`text`) and Discord (`content`) incoming webhooks show it as is; tools read the rest."""
    kind, text = n.kind, n.text
    link = task_url(public_url, task.id)
    line = f"Taskpod: {text}: {task.title} ({task.repo})"
    if task.pr_url and kind in ("pr_opened", "pr_updated", "merged", "merge_failed"):
        line += f" {task.pr_url}"
    elif link.startswith("http"):
        line += f" {link}"
    return {
        "event": f"task.{kind}",
        "id": n.id,
        "at": n.at.isoformat(),
        "text": line,
        "content": line,
        "task": {
            "id": str(task.id), "title": task.title, "repo": task.repo, "ticket_key": task.ticket_key,
            "status": task.status, "failure_reason": task.failure_reason, "attempt": task.attempt,
            "pr_url": task.pr_url, "url": link,
        },
    }


async def deliver_due(sessions, transport: httpx.AsyncBaseTransport | None, master_key: bytes, public_url: str, at: datetime,
                      *, allow_private: bool) -> int:
    """Send the pending webhooks that are due. Each is leased (`webhook_next_at` moved ahead) and its
    attempt counted before it is sent: after a crash it is sent again once the lease is over, and a
    delivery that keeps ending the process still runs out of attempts."""
    async with sessions() as s, s.begin():
        rows = (await s.execute(
            select(Notification).where(Notification.webhook_state == WebhookState.PENDING,
                                       Notification.webhook_next_at <= at)
            .order_by(Notification.id).limit(SEND_BATCH).with_for_update(skip_locked=True))).scalars().all()
        ids = []
        for n in rows:
            if n.webhook_attempts > len(RETRY_DELAYS):
                n.webhook_state, n.webhook_next_at = WebhookState.FAILED, None
                n.webhook_error = "Taskpod was restarted during the last attempt."
                continue
            n.webhook_attempts += 1
            n.webhook_next_at = at + LEASE
            ids.append(n.id)
    if not ids:
        return 0
    await asyncio.gather(*(_deliver(sessions, transport, master_key, public_url, i, at, allow_private) for i in ids))
    return len(ids)


async def _deliver(sessions, transport, master_key: bytes, public_url: str, nid: int, at: datetime,
                   allow_private: bool) -> None:
    async with sessions() as s:
        n = await s.get(Notification, nid)
        if n is None:
            return  # deleted by housekeeping, or with its user
        task = await s.get(Task, n.task_id)
        user = await s.get(User, n.user_id)
        stored = user.notify_webhook if user else None
    error = None
    if not stored:
        error = "The webhook was deleted before the notification was sent."
    else:
        try:
            url = vault.decrypt(master_key, user.id, stored, WEBHOOK_PURPOSE)
            await post(await resolve(url, allow_private=allow_private), payload(n, task, public_url), transport)
        except (WebhookError, vault.VaultError) as exc:
            error = str(exc)
        except Exception as exc:  # whatever it is, it counts as a failed attempt; never log the URL
            error = f"The webhook could not be called ({type(exc).__name__})."
    async with sessions() as s, s.begin():
        n = await s.get(Notification, nid, with_for_update=True)
        if n is None:
            return
        if error is None:
            n.webhook_state = WebhookState.SENT
            n.webhook_error = None
            n.webhook_next_at = None
        elif not stored or n.webhook_attempts > len(RETRY_DELAYS):
            n.webhook_state = WebhookState.FAILED
            n.webhook_error = error
            n.webhook_next_at = None
            log.warning("webhook delivery failed", extra={"notification_id": nid, "user_id": str(n.user_id),
                                                         "error": error})
        else:
            n.webhook_error = error
            n.webhook_next_at = at + RETRY_DELAYS[n.webhook_attempts - 1]


async def send_test(user: User, master_key: bytes, transport: httpx.AsyncBaseTransport | None = None, *,
                    allow_private: bool) -> None:
    """Send one test body to the saved webhook now; raises WebhookError with the reason."""
    if not user.notify_webhook:
        raise WebhookError("No webhook saved.")
    try:
        url = vault.decrypt(master_key, user.id, user.notify_webhook, WEBHOOK_PURPOSE)
    except vault.VaultError as exc:
        raise WebhookError("The saved webhook could not be decrypted; save it again.") from exc
    body = {"event": "test", "id": None, "at": datetime.now().astimezone().isoformat(),
            "text": "Taskpod: test notification. Your webhook works.",
            "content": "Taskpod: test notification. Your webhook works.", "task": None}
    await post(await resolve(url, allow_private=allow_private), body, transport)


def notification_json(n: Notification, task: Task | None) -> dict:
    return {
        "id": n.id, "at": n.at.isoformat(), "kind": n.kind, "text": n.text,
        "task": {"id": str(n.task_id), "title": task.title if task else "", "repo": task.repo if task else "",
                 "url": task_url("", n.task_id)},
        "webhook": {"state": n.webhook_state, "error": n.webhook_error},
    }


async def for_user(s: AsyncSession, user: User, *, after: int | None = None, limit: int = 50) -> list[tuple]:
    q = select(Notification, Task).join(Task, Task.id == Notification.task_id).where(Notification.user_id == user.id)
    if after is not None:
        q = q.where(Notification.id > after).order_by(Notification.id).limit(limit)
    else:
        q = q.order_by(Notification.id.desc()).limit(limit)
    return list((await s.execute(q)).all())


async def delete_old(s: AsyncSession, before: datetime) -> int:
    return (await s.execute(delete(Notification).where(Notification.at < before))).rowcount
