"""`taskpod` command line.

M1 has no web UI. Tasks are submitted with `taskpod submit`, normally run inside the
orchestrator pod (`kubectl exec deploy/taskpod -- taskpod submit ...`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select

from taskpod import logs, questions, vault
from taskpod.config import ConfigError, Settings
from taskpod.db import repo
from taskpod.db.models import Task, TaskEvent, TaskStatus, User

log = logging.getLogger("taskpod.auth")
EXIT_REJECTED = 2


def _settings() -> Settings:
    try:
        return Settings.from_env()
    except ConfigError as exc:
        sys.exit(f"configuration error: {exc}")


def cmd_migrate(_args) -> None:
    from alembic import command
    from alembic.config import Config

    here = Path(__file__).resolve()
    script_dir = os.environ.get("TASKPOD_ALEMBIC_DIR") or str(here.parents[2] / "alembic")
    cfg = Config()
    cfg.set_main_option("script_location", script_dir)
    newer = asyncio.run(_unknown_revisions(cfg))
    if newer:
        # A rollback: a newer release already migrated this database. Migrations stay compatible with
        # older code (BUILD_SPEC, tech stack), so this version runs on the newer schema as it is.
        print(f"the database schema is newer than this version of Taskpod (revision {', '.join(newer)}); "
              "leaving it as it is", file=sys.stderr)
        return
    command.upgrade(cfg, "head")


async def _unknown_revisions(cfg) -> list[str]:
    """The database's schema revisions that this image does not ship."""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(os.environ["TASKPOD_DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            heads = await connection.run_sync(lambda c: MigrationContext.configure(c).get_current_heads())
    finally:
        await engine.dispose()
    known = {script.revision for script in ScriptDirectory.from_config(cfg).walk_revisions()}
    return sorted(set(heads) - known)


async def _worker(_args) -> None:
    from taskpod.git.app_setup import AppProvider
    from taskpod.k8s.cluster import Cluster, load_config
    from taskpod.worker import Worker

    settings = _settings()
    logs.setup()
    load_config()
    sessionmaker = repo.make_sessionmaker(repo.make_engine(settings.database_url))
    worker = Worker(
        settings,
        sessionmaker,
        Cluster(settings.sandbox_namespace, settings.system_namespace),
        AppProvider(settings, sessionmaker),
    )
    await worker.run_forever()


def cmd_serve(args) -> None:
    """Web app and API, with the reconcile loop in the same process (one replica in v1)."""
    import uvicorn

    from taskpod.git.app_setup import AppProvider
    from taskpod.k8s.cluster import Cluster, load_config
    from taskpod.main import DRAIN_SECONDS, create_app

    settings = _settings()
    try:
        settings.require_web()
    except ConfigError as exc:
        sys.exit(f"configuration error: {exc}")
    logs.setup()
    load_config()
    sessionmaker = repo.make_sessionmaker(repo.make_engine(settings.database_url))
    app = create_app(
        settings,
        sessionmaker,
        Cluster(settings.sandbox_namespace, settings.system_namespace),
        AppProvider(settings, sessionmaker),
    )
    server = uvicorn.Server(uvicorn.Config(
        app, host=args.host, port=args.port, proxy_headers=True, forwarded_allow_ips=forwarded_allow_ips(os.environ),
        log_config=None, access_log=False, timeout_graceful_shutdown=DRAIN_SECONDS))
    app.state.stopping = lambda: server.should_exit
    server.run()
    if not server.started:
        sys.exit(3)  # as uvicorn.run does


def forwarded_allow_ips(env) -> str:
    """Peers whose X-Forwarded-For/-Proto headers are trusted: TASKPOD_FORWARDED_ALLOW_IPS, a
    comma-separated list of IPs or CIDRs (e.g. the ingress controller's pod network), or `*`.
    Default: only 127.0.0.1, so a client can't pick its own address or scheme. Nothing that
    matters for security reads them: the OIDC redirect URI comes from TASKPOD_PUBLIC_URL and
    redirects are relative; with the default, logs show the ingress controller's address."""
    return env.get("TASKPOD_FORWARDED_ALLOW_IPS", "").strip() or "127.0.0.1"


def cmd_preflight(args) -> None:
    """Cluster checks; exits 1 when a check fails (a failing Helm hook stops the install)."""
    from taskpod import preflight
    from taskpod.k8s.cluster import load_config

    load_config()
    report = preflight.run(args.phase)
    print(preflight.format_report(report), flush=True)
    try:
        preflight.write_report(report, preflight.Env.from_environ().system_ns)
    except Exception as exc:
        print(f"could not write the report ConfigMap: {type(exc).__name__}", file=sys.stderr)
    if not report["ok"]:
        sys.exit(1)


def cmd_uninstall_cleanup(_args) -> None:
    """Helm pre-delete hook: remove what the orchestrator created at runtime, which Helm does not
    track: users' token Secrets, the preflight report, and leftover task Jobs and Secrets.

    Best effort: every step is tried and errors are printed, but the hook always succeeds, so a
    missing permission or object can never block `helm uninstall`.
    """
    from kubernetes import client

    from taskpod import preflight
    from taskpod.k8s.cluster import REQUEST_TIMEOUT, load_config

    load_config()
    env = preflight.Env.from_environ()
    core, batch = client.CoreV1Api(), client.BatchV1Api()
    managed = "app.kubernetes.io/managed-by=taskpod"
    removed, errors = 0, 0

    def attempt(what: str, fn, *args, **kwargs) -> None:
        nonlocal removed, errors
        try:
            fn(*args, _request_timeout=REQUEST_TIMEOUT, **kwargs)
            removed += 1
        except client.exceptions.ApiException as exc:
            if exc.status != 404:
                errors += 1
                print(f"could not delete {what}: HTTP {exc.status} {exc.reason}", file=sys.stderr)

    def listed(what: str, fn, *args, **kwargs) -> list:
        nonlocal errors
        try:
            return fn(*args, _request_timeout=REQUEST_TIMEOUT, **kwargs).items
        except client.exceptions.ApiException as exc:
            errors += 1
            print(f"could not list {what}: HTTP {exc.status} {exc.reason}", file=sys.stderr)
            return []

    for s in listed("token Secrets", core.list_namespaced_secret, env.system_ns, label_selector=managed):
        attempt(f"Secret {s.metadata.name}", core.delete_namespaced_secret, s.metadata.name, env.system_ns)
    for j in listed("task Jobs", batch.list_namespaced_job, env.sandbox_ns, label_selector=managed):
        attempt(f"Job {j.metadata.name}", batch.delete_namespaced_job, j.metadata.name, env.sandbox_ns,
                propagation_policy="Background")
    for s in listed("task Secrets", core.list_namespaced_secret, env.sandbox_ns, label_selector=managed):
        attempt(f"Secret {s.metadata.name}", core.delete_namespaced_secret, s.metadata.name, env.sandbox_ns)
    attempt(f"ConfigMap {preflight.CONFIGMAP}", core.delete_namespaced_config_map, preflight.CONFIGMAP, env.system_ns)
    print(f"removed {removed} runtime objects, {errors} errors")


async def _seed_user(args) -> None:
    """Create or update a user and store their Claude token in the vault (M1 stand-in for the UI)."""
    from taskpod.k8s.cluster import Cluster, load_config

    settings = _settings()
    token = Path(args.token_file).read_text().strip() if args.token_file else sys.stdin.readline().strip()
    if not token:
        sys.exit("no token given")
    load_config()
    cluster = Cluster(settings.sandbox_namespace, settings.system_namespace)
    engine = repo.make_engine(settings.database_url)
    sessions = repo.make_sessionmaker(engine)
    async with sessions() as s, s.begin():
        user = await repo.get_user_by_subject(s, args.subject)
        if user is None:
            first = (await s.execute(select(User.id).limit(1))).first() is None
            user = User(id=uuid.uuid4(), subject=args.subject, is_admin=first)
            s.add(user)
        user.email = args.email or user.email or ""
        user.display_name = args.name or user.display_name or args.subject
        stored = vault.encrypt(vault.load_master_key(settings.master_key), user.id, token)
        await cluster.write_user_secret(vault.user_secret_name(user.id), stored)
        saved = repo.now()
        user.has_token = True
        user.token_saved_at = saved
        user.token_expires_at = saved + timedelta(days=365)
        user.accepted_notice_at = user.accepted_notice_at or saved
    await engine.dispose()
    print(json.dumps({"user_id": str(user.id), "subject": user.subject, "has_token": True}))


async def _reset_mfa(args) -> None:
    """Turn off two-factor authentication for a user who lost their phone and recovery codes."""
    from taskpod.auth import mfa

    engine = repo.make_engine(_settings().database_url)
    sessions = repo.make_sessionmaker(engine)
    async with sessions() as s, s.begin():
        user = await repo.get_user_by_subject(s, args.subject.strip().lower())
        if user is None:
            await engine.dispose()
            sys.exit(f"no user {args.subject}")
        was_on = mfa.enabled(user)
        mfa.disable(user)
    await engine.dispose()
    print(json.dumps({"subject": user.subject, "mfa_was_on": was_on, "mfa": False}))


async def _set_admin(args) -> None:
    """Give a user the admin role, e.g. after the switch from local accounts to OIDC."""
    engine = repo.make_engine(_settings().database_url)
    sessions = repo.make_sessionmaker(engine)
    async with sessions() as s, s.begin():
        user = await repo.get_user_by_subject(s, args.subject)
        same_email = [] if user else list((await s.execute(
            select(User.subject).where(func.lower(User.email) == args.subject.lower()))).scalars())
        if user is not None:
            user.is_admin = True
            logs.audit(log, "admin_granted", user_id=str(user.id), subject=user.subject, by="cli")
    await engine.dispose()
    if user is None:
        hint = f"; users with that email: {', '.join(same_email)}" if same_email else ""
        sys.exit(f"no user {args.subject}{hint}")
    print(json.dumps({"subject": user.subject, "email": user.email, "is_admin": True}))


async def _submit(args) -> None:
    settings = _settings()
    prompt = Path(args.prompt_file).read_text() if args.prompt_file else args.prompt
    if not prompt:
        sys.exit("--prompt or --prompt-file is required")
    engine = repo.make_engine(settings.database_url)
    sessions = repo.make_sessionmaker(engine)
    async with sessions() as s, s.begin():
        user = await repo.get_user_by_subject(s, args.user)
        if user is None:
            sys.exit(f"unknown user {args.user!r}; create it with `taskpod seed-user`")
        if not user.has_token:
            print(json.dumps({"error": "no_token"}))
            sys.exit(EXIT_REJECTED)
        if not settings.repo_allowed(args.repo):
            print(json.dumps({"error": "repo_not_allowed"}))
            sys.exit(EXIT_REJECTED)
        task = await repo.create_task(
            s, user=user, repo=args.repo, title=args.title, prompt=prompt,
            pipeline=settings.pipeline_for(args.repo), ticket_key=args.ticket_key,
            base_branch=args.base_branch,
        )
        task_id = task.id
    print(json.dumps({"task_id": str(task_id), "status": TaskStatus.QUEUED}), flush=True)
    if args.wait:
        await _follow(sessions, task_id, args.timeout)
    await engine.dispose()


async def _follow(sessions, task_id: uuid.UUID, timeout: int) -> None:
    last_event = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        async with sessions() as s:
            task = await s.get(Task, task_id)
            events = (await s.execute(
                select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.id > last_event)
                .order_by(TaskEvent.id)
            )).scalars().all()
        for e in events:
            print(f"{e.at:%H:%M:%S} [{e.stage}] {e.line}", file=sys.stderr, flush=True)
            last_event = e.id
        if task.status in TaskStatus.TERMINAL or task.status == TaskStatus.NEEDS_INPUT:
            print(json.dumps(_task_json(task)), flush=True)
            return
        if loop.time() > deadline:
            sys.exit(f"task {task_id} still {task.status} after {timeout}s")
        await asyncio.sleep(2)


def _task_json(task: Task) -> dict:
    return {
        "task_id": str(task.id), "status": task.status, "failure_reason": task.failure_reason,
        "failure_detail": task.failure_detail, "work_branch": task.work_branch,
        "job_name": task.job_name, "isolation": task.isolation, "pr_url": task.pr_url,
        "commit_sha": task.commit_sha, "attempt": task.attempt, "pipeline": task.pipeline,
        "questions": task.questions,
    }


async def _answer(args) -> None:
    """Answer the questions of a `needs_input` task and requeue it (M1b stand-in for the API)."""
    from taskpod.redact import Redactor

    settings = _settings()
    answers = Path(args.answers_file).read_text() if args.answers_file else args.answers
    if not answers or not answers.strip():
        sys.exit("--answers or --answers-file is required")
    engine = repo.make_engine(settings.database_url)
    sessions = repo.make_sessionmaker(engine)
    async with sessions() as s, s.begin():
        task = await s.get(Task, uuid.UUID(args.task_id), with_for_update=True)
        if task is None:
            sys.exit("no such task")
        try:
            items = json.loads(answers)
        except json.JSONDecodeError:
            items = None
        if isinstance(items, list) and task.status == TaskStatus.NEEDS_INPUT:  # BUILD_SPEC 10.5
            try:
                answers = questions.encode_answers(questions.parse_questions(task.questions), items)
            except questions.InvalidAnswers as exc:
                print(json.dumps({"error": "invalid_answers", "detail": str(exc)}))
                sys.exit(EXIT_REJECTED)
        try:
            await repo.answer_task(s, task, answers, Redactor())
        except repo.NotWaitingForInput as exc:
            print(json.dumps({"error": "not_needs_input", "detail": str(exc)}))
            sys.exit(EXIT_REJECTED)
        task_id = task.id
    print(json.dumps({"task_id": str(task_id), "status": TaskStatus.QUEUED}), flush=True)
    if args.wait:
        await _follow(sessions, task_id, args.timeout)
    await engine.dispose()


async def _show(args) -> None:
    settings = _settings()
    engine = repo.make_engine(settings.database_url)
    sessions = repo.make_sessionmaker(engine)
    async with sessions() as s:
        task = await s.get(Task, uuid.UUID(args.task_id))
    if task is None:
        sys.exit("no such task")
    print(json.dumps(_task_json(task)))
    await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="taskpod")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply database migrations")
    sub.add_parser("worker", help="run the reconcile loop only")
    p = sub.add_parser("serve", help="run the web app, API and reconcile loop")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)

    p = sub.add_parser("preflight", help="run the cluster checks and write the report ConfigMap")
    p.add_argument("--phase", choices=("hook", "full"), default="full")
    sub.add_parser("uninstall-cleanup", help="Helm pre-delete hook: remove runtime-created objects")

    p = sub.add_parser("seed-user", help="create a user and save their Claude token (M1)")
    p.add_argument("--subject", required=True)
    p.add_argument("--email")
    p.add_argument("--name")
    p.add_argument("--token-file", help="file with the token from `claude setup-token`; default: stdin")

    p = sub.add_parser("reset-mfa", help="turn off two-factor authentication for a user (lost phone)")
    p.add_argument("subject", help="user name")

    p = sub.add_parser("set-admin", help="give a user the admin role")
    p.add_argument("subject", help="user name, or with OIDC the provider's user id (`sub`)")

    p = sub.add_parser("submit", help="create a task")
    p.add_argument("--repo", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--prompt")
    p.add_argument("--prompt-file")
    p.add_argument("--ticket-key")
    p.add_argument("--base-branch", default="main")
    p.add_argument("--user", default=os.environ.get("TASKPOD_SUBMIT_USER", "admin"))
    p.add_argument("--wait", action="store_true", help="follow the log until the task ends")
    p.add_argument("--timeout", type=int, default=7200)

    p = sub.add_parser("answer", help="answer a needs_input task and requeue it")
    p.add_argument("task_id")
    p.add_argument("--answers", help="plain text, or a JSON list of {\"id\", \"choice\", \"note\"} per question")
    p.add_argument("--answers-file")
    p.add_argument("--wait", action="store_true", help="follow the log until the task ends")
    p.add_argument("--timeout", type=int, default=7200)

    p = sub.add_parser("show", help="print a task as JSON")
    p.add_argument("task_id")

    args = parser.parse_args(argv)
    if args.command == "migrate":
        cmd_migrate(args)
    elif args.command == "serve":
        cmd_serve(args)
    elif args.command == "preflight":
        cmd_preflight(args)
    elif args.command == "uninstall-cleanup":
        cmd_uninstall_cleanup(args)
    elif args.command == "worker":
        asyncio.run(_worker(args))
    elif args.command == "seed-user":
        asyncio.run(_seed_user(args))
    elif args.command == "reset-mfa":
        asyncio.run(_reset_mfa(args))
    elif args.command == "set-admin":
        asyncio.run(_set_admin(args))
    elif args.command == "submit":
        asyncio.run(_submit(args))
    elif args.command == "answer":
        asyncio.run(_answer(args))
    elif args.command == "show":
        asyncio.run(_show(args))


if __name__ == "__main__":
    main()
