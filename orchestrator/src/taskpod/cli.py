"""`taskpod` command line.

M1 has no web UI. Tasks are submitted with `taskpod submit`, normally run inside the
orchestrator pod (`kubectl exec deploy/taskpod -- taskpod submit ...`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from taskpod import logs, vault
from taskpod.config import ConfigError, Settings
from taskpod.db import repo
from taskpod.db.models import Task, TaskEvent, TaskStatus, User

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
    command.upgrade(cfg, "head")


async def _worker(_args) -> None:
    from taskpod.git.github import GitHubApp
    from taskpod.k8s.cluster import Cluster, load_config
    from taskpod.worker import Worker

    settings = _settings()
    logs.setup()
    load_config()
    engine = repo.make_engine(settings.database_url)
    worker = Worker(
        settings,
        repo.make_sessionmaker(engine),
        Cluster(settings.sandbox_namespace, settings.system_namespace),
        GitHubApp(settings.github_app_id, settings.github_app_private_key, settings.git_host),
    )
    await worker.run_forever()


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
    sub.add_parser("worker", help="run the reconcile loop")

    p = sub.add_parser("seed-user", help="create a user and save their Claude token (M1)")
    p.add_argument("--subject", required=True)
    p.add_argument("--email")
    p.add_argument("--name")
    p.add_argument("--token-file", help="file with the token from `claude setup-token`; default: stdin")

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
    p.add_argument("--answers")
    p.add_argument("--answers-file")
    p.add_argument("--wait", action="store_true", help="follow the log until the task ends")
    p.add_argument("--timeout", type=int, default=7200)

    p = sub.add_parser("show", help="print a task as JSON")
    p.add_argument("task_id")

    args = parser.parse_args(argv)
    if args.command == "migrate":
        cmd_migrate(args)
    elif args.command == "worker":
        asyncio.run(_worker(args))
    elif args.command == "seed-user":
        asyncio.run(_seed_user(args))
    elif args.command == "submit":
        asyncio.run(_submit(args))
    elif args.command == "answer":
        asyncio.run(_answer(args))
    elif args.command == "show":
        asyncio.run(_show(args))


if __name__ == "__main__":
    main()
